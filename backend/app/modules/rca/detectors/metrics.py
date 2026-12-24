"""Resource and request-level anomalies from Prometheus, for every namespace in scope."""
# fmt: off
# isort: skip_file

from __future__ import annotations

from statistics import median

from app.integrations.prometheus import client as prom
from app.modules.rca.detectors import (
    Context, Found, Points, ended_at, from_unix, hhmm, last_onset, linear_trend, series_values,
    step_up)
from app.modules.rca.model import Entity
from app.modules.rca.topology import workload

MEMORY_SHARE = 0.9
THROTTLE_SHARE = 0.25
# MemoryLeak: a steady climb (r² ≥ 0.8) already past 60% of the limit that, continued, reaches the
# limit within this many seconds.
LEAK_MIN_LEVEL = 0.6
LEAK_MIN_R2 = 0.8
LEAK_HORIZON = 2 * 3600
SEASONAL_FACTOR = 1.5
DAY = 86400
MAX_SERIES = 200

_SEL = 'namespace=~"{ns}", container!="", container!="POD"'
_BY = "(namespace, pod, container)"
# max_over_time per step: a container OOM-killed every 30 s lives between two samples, so plain
# samples miss exactly the peaks that matter.
_MEMORY = (
    f"max by {_BY} (max_over_time(container_memory_working_set_bytes{{{_SEL}}}[{{step}}s])) / on "
    f"{_BY} max by {_BY} "
    '(kube_pod_container_resource_limits{namespace=~"{ns}", resource="memory"})')
_THROTTLE = (f"sum by {_BY} (rate(container_cpu_cfs_throttled_periods_total{{{_SEL}}}[1m]))"
             f" / sum by {_BY} (rate(container_cpu_cfs_periods_total{{{_SEL}}}[1m]))")
_HTTP, _APP = "http_server_request_duration_seconds", 'k8s_namespace_name=~"{ns}"'
_WL = "k8s_namespace_name, k8s_deployment_name"
_ALL = f"sum by ({_WL}) (rate({_HTTP}_count{{{_APP}}}[1m]))"
# A workload that never answered 5xx has no 5xx series: "or all * 0" makes its share 0 instead of
# no sample, so the first errors after a quiet start are a step up from 0.
_ERRORS = (f'(sum by ({_WL}) (rate({_HTTP}_count{{{_APP}, http_response_status_code=~"5.."}}'
           f"[1m])) or {_ALL} * 0) / {_ALL}")
_LATENCY = f"histogram_quantile(0.95, sum by ({_WL}, le) (rate({_HTTP}_bucket{{{_APP}}}[1m])))"


def _step(ctx: Context) -> int:
    return max(15, ctx.minutes * 60 // 120)


async def _range(ctx: Context, template: str, *, shift: int = 0) -> list[dict]:
    query = template.replace("{ns}", ctx.namespace_regex()).replace("{step}", str(_step(ctx)))
    end = ctx.end.timestamp() - shift
    return (await prom.query_range(
        query, minutes=ctx.minutes, step_seconds=_step(ctx), end=end))[:MAX_SERIES]


async def _resources(ctx: Context, found: Found) -> None:
    for template, type_, line, label in (
        (_MEMORY, "MemoryNearLimit", MEMORY_SHARE, "memory working set / limit"),
        (_THROTTLE, "CpuThrottling", THROTTLE_SHARE, "CPU periods throttled"),
    ):
        for s in await _range(ctx, template):
            m, points = s.get("metric") or {}, series_values(s)
            if not points:
                continue
            pod = ctx.topo.ensure_pod(m.get("namespace", ""), m.get("pod", "?"))
            container = m.get("container", "?")
            # Throttling comes and goes with load: time the stretch going on now. Memory falls
            # after an OOM kill and climbs again: its first crossing is the one that killed.
            if type_ == "CpuThrottling":
                i = last_onset(points, line)
            else:
                i = next((i for i, (_, v) in enumerate(points) if v >= line), None)
                if i is None:
                    _leak(found, pod, container, points)
            if i is None:
                continue
            at, peak = from_unix(points[i][0]), max(v for _, v in points)
            found.add(type_, pod, at, f"{container}: {label} reached {peak:.0%}",
                      ("prometheus", f"{pod.name}/{container}: {label} first ≥ {line:.0%} at "
                       f"{hhmm(at)}, peak {peak:.0%}", at),
                      end=ended_at(points, line), container=container, peak=round(peak, 3),
                      chronic=i == 0)  # over the line at the first sample: a standing state


def _leak(found: Found, pod: Entity, container: str, points: Points) -> None:
    """Memory climbing steadily toward the limit, before it gets there."""
    (slope, r2), (last_t, last) = linear_trend(points), points[-1]
    if slope <= 0 or r2 < LEAK_MIN_R2 or last < LEAK_MIN_LEVEL:
        return
    eta, growth = (1.0 - last) / slope, slope * 3600  # seconds until the limit; share per hour
    if eta > LEAK_HORIZON:
        return
    found.add("MemoryLeak", pod, from_unix(points[0][0]),
              f"{container}: memory rising {growth:.0%} of the limit per hour, now {last:.0%}",
              ("prometheus", f"{pod.name}/{container}: working set {last:.0%} of limit, "
               f"+{growth:.0%}/h (r²={r2:.2f}); limit reached in ~{eta / 60:.0f} min at this rate",
               from_unix(last_t)), container=container, growth_per_hour=round(growth, 3),
              r2=round(r2, 2))


# What counts as a step up: 5xx share reaches 5%; p95 at least doubles AND reaches 50 ms.
ERROR_STEP = {"min_absolute": 0.05}
LATENCY_STEP = {"min_ratio": 2.0, "min_absolute": 0.05}


async def _by_workload(ctx: Context, template: str, *, shift: int = 0) -> dict[tuple, Points]:
    """{(namespace, Deployment): its series}."""
    labels = ("k8s_namespace_name", "k8s_deployment_name")
    return {tuple((s.get("metric") or {}).get(k, "") for k in labels): series_values(s)
            for s in await _range(ctx, template, shift=shift)}


async def _requests(ctx: Context, found: Found) -> None:
    for template, type_, limits, what, fmt in (
        (_ERRORS, "ErrorRateSpike", ERROR_STEP, "5xx share", "{:.0%}".format),
        (_LATENCY, "LatencySpike", LATENCY_STEP, "p95 latency", "{:.2f}s".format),
    ):
        today = await _by_workload(ctx, template)
        yesterday = await _by_workload(ctx, template, shift=DAY) if today else {}
        for (ns, name), points in today.items():
            hit = step_up(points, **limits) if name else None
            if hit is None:
                continue
            i, before, now = hit
            usual = [v for _, v in yesterday.get((ns, name), [])[i:]]
            if usual and now <= SEASONAL_FACTOR * median(usual):
                continue  # as high as at the same time yesterday: the daily pattern
            at = from_unix(points[i][0])
            text = f"{ns}/{name}: {what} {fmt(now)} from {hhmm(at)}, before {fmt(before)}"
            if usual:
                text += f", yesterday at this time {fmt(median(usual))}"
            found.add(type_, workload(ns, name), at,
                      f"{name}: {what} {fmt(now)} (baseline {fmt(before)})",
                      ("prometheus", f"{text} (Beyla)", at),
                      value=round(now, 4), baseline=round(before, 4))


async def detect(ctx: Context, found: Found) -> None:
    try:
        await _resources(ctx, found)
        await _requests(ctx, found)
    except prom.PrometheusError as exc:
        ctx.warnings.append(f"Metrics unavailable (Prometheus): {exc}")
