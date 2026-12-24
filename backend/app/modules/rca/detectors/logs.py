"""Error-log anomalies per pod, the NEW error templates, and who a failing pod talks to."""
# fmt: off
# isort: skip_file

from __future__ import annotations

from collections import Counter
from datetime import datetime

from drain3 import TemplateMiner
from drain3.template_miner_config import TemplateMinerConfig

from app.integrations.loki import client as loki
from app.modules.rca.detectors import (
    Context, Found, Points, Step, fill_steps, from_unix, hhmm, series_values, step_up)
from app.modules.rca.topology import candidate_hosts
from app.modules.tools.builtin.logs import ERROR_PATTERN

MAX_PODS = 5
MAX_LINES = 300
MAX_TEMPLATES = 3
MIN_LINES_PER_MINUTE = 5
BASELINE_HOURS = 6
MAX_CRASHING_PODS = 5

# Lines that SAY they are info/debug are dropped even when they contain the word "error" in a field
# (Grafana logs `ErrorCode:` at level=info constantly).
_NOT_INFO = "!~ `(?i)level=(info|debug|trace)`"
_COUNT = ('sum by (namespace, pod) (count_over_time({{namespace=~"{ns}"}} |~ `{rx}` ' + _NOT_INFO
          + " [{step}s]))")
_LINES = '{{namespace="{ns}", pod="{pod}"}} |~ `{rx}` ' + _NOT_INFO


def new_templates(lines: list[tuple[float, str]], since: float) -> list[tuple[str, int]]:
    """Drain3 templates first seen at/after `since` (unix s), most frequent first."""
    config = TemplateMinerConfig()
    config.profiling_enabled, config.drain_sim_th, config.drain_depth = False, 0.5, 4
    miner = TemplateMiner(config=config)
    born_after: list[int] = []
    counts: Counter[int] = Counter()
    for ts, text in sorted(lines):  # oldest first: a template's cluster is born with its first line
        result = miner.add_log_message(text[:1000])
        counts[result["cluster_id"]] += 1
        if result["change_type"] == "cluster_created" and ts >= since:
            born_after.append(result["cluster_id"])
    templates = {c.cluster_id: c.get_template() for c in miner.drain.clusters}
    ranked = sorted(born_after, key=lambda c: -counts[c])
    return [(templates[c], counts[c]) for c in ranked if c in templates]


def dependencies_from_lines(ctx: Context, namespace: str, pod_name: str, lines: list[str]) -> int:
    """Add `log` dependency edges for Services named in the pod's error lines."""
    owner = ctx.topo.pod_owner(ctx.topo.ensure_pod(namespace, pod_name))
    hosts = (h for line in lines for h in candidate_hosts(line[:2000])) if owner else ()
    services = (ctx.topo.resolve_host(h, namespace) for h in hosts)
    return sum(ctx.topo.add_dependency(owner, svc, "log") for svc in services if svc)


async def _error_lines(ctx: Context, ns: str, pod: str, minutes: int,
                       end: datetime) -> list[tuple[float, str]]:
    """(unix time, text) of the pod's error lines in the `minutes` before `end`."""
    lines = await loki.query_range(_LINES.format(ns=ns, pod=pod, rx=ERROR_PATTERN),
                                   minutes=minutes, limit=MAX_LINES, end=end.timestamp())
    return [(line.ts_ns / 1e9, line.line) for line in lines]


def count_step(minutes: int) -> int:
    """Seconds per count: 15 s like the metric detectors, more for a long window."""
    return max(15, minutes * 60 // 120)


def error_step_up(points: Points, start: float, end: float,
                  step: int) -> tuple[Points, Step | None]:
    """The error-line counts of one pod over the whole window (0 where Loki has no sample), and
    where they step up: a change point, else a burst."""
    points = fill_steps(points, start, end, step)
    least = max(2.0, MIN_LINES_PER_MINUTE * step / 60)
    return points, step_up(points, min_absolute=least)


async def _spikes(ctx: Context, found: Found) -> None:
    """Pods whose error lines jumped, the worst first, each with the lines that are new."""
    step, end = count_step(ctx.minutes), ctx.end.timestamp()
    query = _COUNT.format(ns=ctx.namespace_regex(), rx=ERROR_PATTERN, step=step)
    hits = []
    for s in await loki.metric_range(query, minutes=ctx.minutes, step_seconds=step, end=end):
        m = s.get("metric") or {}
        points, hit = error_step_up(series_values(s), end - ctx.minutes * 60, end, step)
        if hit and m.get("pod"):
            i, before, now = hit
            hits.append((now, before, points[i][0], m.get("namespace", ""), m["pod"]))
    hits.sort(key=lambda h: -h[0])

    for now, before, since, ns, pod in hits[:MAX_PODS]:
        at, templates = from_unix(since), []
        try:
            window = await _error_lines(ctx, ns, pod, ctx.minutes, ctx.end)
            # A long baseline keeps an hourly cron's errors from looking new.
            history = await _error_lines(ctx, ns, pod, BASELINE_HOURS * 60, ctx.start)
            templates = new_templates([*history, *window], since)[:MAX_TEMPLATES]
            dependencies_from_lines(ctx, ns, pod, [text for _, text in window])
        except loki.LokiError as exc:
            ctx.warnings.append(f"Log lines of {ns}/{pod} unavailable: {exc}")
        found.add("LogErrorSpike", ctx.topo.ensure_pod(ns, pod), at,
                  f"Error logs on {pod} jumped to {now:.0f} per {step}s (before {before:.0f})",
                  ("loki", f"{ns}/{pod}: {now:.0f} error lines per {step}s from {hhmm(at)}, "
                   f"before {before:.0f}", at),
                  *[("loki", f"new error ×{n}: {text}", None) for text, n in templates],
                  templates=[text for text, _ in templates])


async def _crashing_pods(ctx: Context, found: Found) -> None:
    """Who crash-looping pods fail to reach: often the root cause sits there."""
    crashing = [e.entity for e in found.all()
                if e.type in ("CrashLoop", "RestartSpike") and e.entity.kind == "Pod"]
    for pod in crashing[:MAX_CRASHING_PODS]:
        if f"LogErrorSpike:{pod.key}" in found.events:
            continue  # _spikes read its lines
        try:
            window = await _error_lines(ctx, pod.namespace or "", pod.name, ctx.minutes, ctx.end)
        except loki.LokiError:
            continue
        dependencies_from_lines(ctx, pod.namespace or "", pod.name, [text for _, text in window])


async def detect(ctx: Context, found: Found) -> None:
    try:
        await _spikes(ctx, found)
        await _crashing_pods(ctx, found)
    except loki.LokiError as exc:
        ctx.warnings.append(f"Logs unavailable (Loki): {exc}")
