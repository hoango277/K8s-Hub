"""Which service is faulty: Multi-source BARO, run with its authors' code.

BARO (FSE 2024, doi 10.1145/3660805): BOCPD finds when the anomaly started, then every
series is scored by how far it moved, in units of its normal spread. Multi-source BARO
(RCAEval, WWW 2025, doi 10.1145/3701716.3715290) scores log-template counts the same way.
This module only builds their inputs — per-workload metrics every 15 s, every pod log
line — and calls `bocpd` (fse-baro), `log_series` and `mmbaro` (RCAEval) unchanged.
`combine` then lets the causal graph explain each ranked service.

The anomaly start is the earlier of BOCPD's first change point and `hint`, when the
detectors saw the requests step up. BOCPD was built for per-second data; on 24 points
at 15 s it often settles on nothing (Chaos Mesh s03–s05 on lab1: a catalogue latency
0.01 → 0.9 s went unseen) or minutes late. RCAEval itself calls mmbaro with the
injection time given, the detection step being separate.
"""

from __future__ import annotations

import asyncio
import math
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from app.integrations.loki import client as loki
from app.integrations.prometheus import client as prom
from app.modules.rca.causality import CausalGraph
from app.modules.rca.detectors import Found, hhmm
from app.modules.rca.model import Entity, Hypothesis
from app.modules.rca.topology import Topology, workload

STEP = 15  # seconds, as in RCAEval's data
MAX_MINUTES = 120
MAX_LOG_LINES = 150_000  # all lines or none: a sample would skew the counts
MIN_NORMAL_POINTS = 4  # as the authors' robust_scorer_dict
TOP_SERVICES = 5

_POD = 'namespace=~"{ns}", container!="", container!="POD"'
_APP = 'k8s_namespace_name=~"{ns}"'
_WL = "k8s_namespace_name, k8s_deployment_name"
_HTTP = "http_server_request_duration_seconds"
QUERIES = {  # per pod (cAdvisor) or per Deployment (Beyla); pods are summed per workload
    "cpu": f"sum by (namespace, pod) (rate(container_cpu_usage_seconds_total{{{_POD}}}[1m]))",
    "mem": f"sum by (namespace, pod) (container_memory_working_set_bytes{{{_POD}}})",
    "latency-90": (
        f"histogram_quantile(0.9, sum by ({_WL}, le) (rate({_HTTP}_bucket{{{_APP}}}[1m])))"
    ),
    "error": (
        f'sum by ({_WL}) (rate({_HTTP}_count{{{_APP}, http_response_status_code=~"5.."}}[1m]))'
    ),
}
SIGNAL_TEXT = {
    "cpu": "CPU usage",
    "mem": "memory working set",
    "latency-90": "p90 request latency",
    "error": "5xx responses per second",
}


@dataclass
class RankedService:
    rank: int
    namespace: str
    name: str
    column: str  # its best column, e.g. "sock-shop/carts_cpu"
    signal: str  # fixed text, never cluster data
    template: str = ""  # Drain3 template of a log column: cluster data, evidence only

    @property
    def entity(self) -> Entity:
        return workload(self.namespace, self.name)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ServiceRanking:
    anomaly_at: datetime | None
    services: list[RankedService] = field(default_factory=list)
    columns: dict[str, int] = field(default_factory=dict)
    note: str = ""
    start_from: str = ""  # "bocpd" or "detectors": where the anomaly start came from

    def to_json(self) -> dict[str, Any]:
        return {
            "method": "Multi-source BARO (fse-baro 0.2.2, RCAEval 1.12.3)",
            "anomaly_at": self.anomaly_at.isoformat() if self.anomaly_at else None,
            "start_from": self.start_from,
            "services": [s.to_json() for s in self.services],
            "columns": self.columns,
            "note": self.note,
        }


def service_of(column: str) -> str:
    """`<ns>/<workload>` of a column (DNS-1123 names hold no "_")."""
    return column.split("_", 1)[0]


def _owner_key(topo: Topology, ns: str, pod: str) -> str | None:
    owner = topo.pod_owner(topo.ensure_pod(ns, pod)) if ns and pod else None
    return f"{owner.namespace}/{owner.name}" if owner else None


async def _metrics(
    topo: Topology, ns_regex: str, minutes: int, end: float
) -> tuple[dict[str, dict[int, float]], list[str]]:
    results = await asyncio.gather(
        *(
            prom.query_range(
                q.replace("{ns}", ns_regex), minutes=minutes, step_seconds=STEP, end=end
            )
            for q in QUERIES.values()
        ),
        return_exceptions=True,
    )
    columns: dict[str, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    warnings = []
    for signal, result in zip(QUERIES, results, strict=True):
        if isinstance(result, BaseException):
            warnings.append(f"BARO could not read {SIGNAL_TEXT[signal]}: {result}")
            continue
        for s in result:
            m = s.get("metric") or {}
            if "pod" in m:
                key = _owner_key(topo, m.get("namespace", ""), m["pod"])
            else:
                ns, name = m.get("k8s_namespace_name"), m.get("k8s_deployment_name")
                key = f"{ns}/{name}" if ns and name else None
            if key is None:
                continue
            for ts, value in s.get("values") or []:
                if not math.isnan(v := float(value)):
                    columns[f"{key}_{signal}"][int(float(ts))] += v
    return {c: dict(v) for c, v in columns.items()}, warnings


async def _logs(
    topo: Topology, ns_regex: str, minutes: int, end: float
) -> tuple[list[dict[str, Any]], str | None]:
    """Every pod log line in the window, or why logs are left out. Counted first."""
    selector = f'{{namespace=~"{ns_regex}", pod!=""}}'
    try:
        counts = await loki.metric_range(
            f"sum(count_over_time({selector}[{STEP}s]))",
            minutes=minutes,
            step_seconds=STEP,
            end=end,
        )
        total = sum(float(v) for s in counts for _, v in s.get("values") or [])
        if total > MAX_LOG_LINES:
            return (
                [],
                f"BARO left logs out: {int(total)} lines in the window (max {MAX_LOG_LINES}).",
            )
        lines = await loki.lines_between(
            selector, start=end - minutes * 60, end=end, max_lines=MAX_LOG_LINES
        )
    except loki.LokiError as exc:
        return [], f"BARO left logs out: {exc}"
    rows = []
    for line in lines:
        if key := _owner_key(topo, line.labels.get("namespace", ""), line.labels.get("pod", "")):
            rows.append({"timestamp": line.ts_ns, "container_name": key, "message": line.line})
    return rows, None


def _run(
    grid: list[int],
    metrics: dict[str, dict[int, float]],
    log_rows: list[dict[str, Any]],
    hint: float | None = None,
) -> tuple[int | None, str, list[str], dict[str, str], int]:
    """The authors' code: (anomaly start, its source, ranked columns, log templates, log
    columns)."""
    import pandas as pd
    from baro.anomaly_detection import bocpd
    from RCAEval.convert.derive import log_series
    from RCAEval.e2e.baro import mmbaro

    frame = pd.DataFrame(
        {"time": grid, **{c: [v.get(t) for t in grid] for c, v in metrics.items()}}
    )
    frame = frame.ffill().fillna(0)
    series = frame.drop(columns=["time"])
    # bocpd watches latency/error columns (all if none), skips queue-master and rabbitmq,
    # and fails when every watched column is constant: that is no anomaly.
    watched = [
        c for c in series.columns
        if ("latency" in c or "_error" in c) and "queue-master" not in c and "rabbitmq_" not in c
    ] or list(series.columns)  # fmt: skip
    starts: list[tuple[int, str]] = []
    if not (series[watched].nunique() <= 1).all():
        # First change point, as the authors' reproduce_baro; bocpd always adds len(series).
        cps = [i for i in bocpd(series) if MIN_NORMAL_POINTS <= i < len(grid)]
        starts += [(cps[0], "bocpd")] if cps else []
    if hint is not None:
        i = next((i for i, t in enumerate(grid) if t >= hint), len(grid))
        starts += [(i, "detectors")] if MIN_NORMAL_POINTS <= i < len(grid) else []
    if not starts:
        return None, "", [], {}, 0
    start, source = min(starts)

    templates: dict[str, str] = {}
    logts = pd.DataFrame({"time": grid})
    if log_rows:
        logts, clusters, _ = log_series(pd.DataFrame(log_rows))
        for column in logts.columns[1:]:
            container, cid = column.rsplit("_", 1)
            text = str(clusters.get(cid, {}).get("template", ""))
            templates[column] = text.removeprefix(f"{container}_")
    # mmbaro expects 1 s samples and keeps one row in 15: spread the 15 s rows over seconds.
    per_second = frame.set_index("time").reindex(range(grid[0], grid[-1] + 1)).ffill().reset_index()
    out = mmbaro({"metric": per_second, "logts": logts}, inject_time=grid[start], dataset="re2-ss")
    return grid[start], source, list(out["ranks"]), templates, len(logts.columns) - 1


async def rank_services(
    topo: Topology,
    namespaces: set[str],
    start: datetime,
    end: datetime,
    *,
    hint: datetime | None = None,
) -> tuple[ServiceRanking, list[str]]:
    """`hint`: when the detectors saw requests step up, if they did (see the docstring)."""
    minutes = max(1, min(MAX_MINUTES, math.ceil((end - start).total_seconds() / 60)))
    ns_regex = "|".join(sorted(namespaces))
    (metrics, warnings), (log_rows, log_note) = await asyncio.gather(
        _metrics(topo, ns_regex, minutes, end.timestamp()),
        _logs(topo, ns_regex, minutes, end.timestamp()),
    )
    warnings += [log_note] if log_note else []
    grid = sorted({ts for column in metrics.values() for ts in column})
    if len(grid) < 2 * MIN_NORMAL_POINTS:
        return ServiceRanking(None, note="Not enough metric points for BARO."), warnings

    inject, source, ranks, templates, n_logs = await asyncio.to_thread(
        _run, grid, metrics, log_rows, hint.timestamp() if hint else None
    )
    ranking = ServiceRanking(
        datetime.fromtimestamp(inject, UTC) if inject is not None else None,
        columns={"metrics": len(metrics), "logs": n_logs},
        start_from=source,
    )
    if inject is None:
        ranking.note = (
            "No anomaly start: BOCPD found no change point in latency or errors, and no "
            "detector saw requests step up."
        )
        return ranking, warnings
    for column in ranks:
        key, suffix = column.split("_", 1)
        if "/" not in key or any(f"{s.namespace}/{s.name}" == key for s in ranking.services):
            continue
        ns, name = key.split("/", 1)
        signal = SIGNAL_TEXT.get(suffix, "count of one log template")
        template = "" if suffix in SIGNAL_TEXT else templates.get(column, "")[:200]
        ranking.services.append(
            RankedService(len(ranking.services) + 1, ns, name, column, signal, template)
        )
        if len(ranking.services) == TOP_SERVICES:
            break
    return ranking, warnings


# --- with the causal graph ---------------------------------------------------------------


def _service(topo: Topology, entity: Entity) -> str | None:
    if entity.kind == "Workload":
        return f"{entity.namespace}/{entity.name}"
    if entity.kind == "Pod":
        return _owner_key(topo, entity.namespace or "", entity.name)
    if entity.kind == "Service":
        backing = sorted(topo.related(entity, "backend_workloads"), key=lambda w: w.key)
        return f"{backing[0].namespace}/{backing[0].name}" if backing else None
    return None


def _below(graph: CausalGraph, root: str) -> dict[str, tuple[list[str], list[str]]]:
    """Every event below `root`, with the shortest chain (events, rules) to it."""
    effects = defaultdict(list)
    for e in graph.edges:
        effects[e.cause].append(e)
    found = {root: ([root], [])}
    queue = deque([root])
    while queue:
        node = queue.popleft()
        chain, rules = found[node]
        for e in effects[node]:
            if e.effect not in found:
                found[e.effect] = ([*chain, e.effect], [*rules, e.rule])
                queue.append(e.effect)
    return found


def combine(
    ranking: ServiceRanking,
    candidates: list[Hypothesis],
    graph: CausalGraph,
    topo: Topology,
    found: Found,
    k: int,
) -> list[Hypothesis]:
    """Top `k` causes, in this order:

    1. graph roots that explain a service BARO ranked, in the GRAPH's order: a root
       explains a service when one of its events lies below the root (BARO may rank the
       front-end while CpuThrottling(carts) → … → LatencySpike(front-end) is the cause);
       a root adds nothing when the services it explains are already explained;
    2. the other roots: Kubernetes evidence BARO cannot see. A pod that is down has
       no series left to rank (Chaos Mesh s07 on lab1: catalogue's pod failed, BARO's
       top 5 was noise, and three MetricAnomaly pushed CrashLoop(catalogue) out);
    3. a MetricAnomaly event for each service BARO ranked that no root explains, in
       BARO's order: what only the statistics saw.

    BARO says WHICH services moved; which cause comes first is the graph's call
    (PageRank, then the earlier event). On lab1 BARO's own first place was often a
    near-constant series that barely moved — idle memory (Chaos Mesh s01), a callee
    0.06 s slower (s04, delay on orders: payment ranked first) — because a series with
    a tiny IQR scores high for any change; its top 5 held the faulty service.
    """
    service = {e: _service(topo, ev.entity) for e, ev in graph.events.items()}
    below = {h.event_id: _below(graph, h.event_id) for h in candidates}
    explains = {root: {service.get(e) for e in events} for root, events in below.items()}
    keys = [f"{s.namespace}/{s.name}" for s in ranking.services]
    out: list[Hypothesis] = []
    explained: set[str] = set()
    for h in candidates:
        if len(out) == k:
            break
        mine = [key for key in keys if key in explains[h.event_id] and key not in explained]
        if not mine:
            continue
        explained |= explains[h.event_id]
        if mine[0] not in {service.get(e) for e in h.chain}:
            # Show the way down to the best-ranked BARO service it explains.
            ends = [c for e, c in below[h.event_id].items() if service.get(e) == mine[0]]
            chain, rules = min(ends, key=lambda c: len(c[0]))
            h = replace(h, chain=chain, rules=rules)
        out.append(h)
    explainable = set().union(*explains.values()) if explains else set()
    unexplained = [
        s for s, key in zip(ranking.services, keys, strict=True) if key not in explainable
    ]
    used = {h.event_id for h in out}
    out += [h for h in candidates if h.event_id not in used][: k - len(out)]
    out += [_anomaly(s, ranking.anomaly_at, graph, found) for s in unexplained[: k - len(out)]]
    return [replace(h, rank=i) for i, h in enumerate(out, start=1)]


def _anomaly(
    svc: RankedService, at: datetime | None, graph: CausalGraph, found: Found
) -> Hypothesis:
    """A MetricAnomaly cause for a service no graph root explains."""
    at = at or datetime.now(UTC)
    evidence = [("baro", f"{svc.column} ({svc.signal}) moved furthest from normal after "
                 f"{hhmm(at)}; BARO rank {svc.rank}", at)]  # fmt: skip
    if svc.template:
        evidence.append(("baro", f"Log template: {svc.template}", at))
    summary = f"Ranked #{svc.rank} by Multi-source BARO: {svc.signal}"
    ev = found.add("MetricAnomaly", svc.entity, at, summary, evidence=evidence,
                   baro_rank=svc.rank, column=svc.column)  # fmt: skip
    graph.events[ev.id] = ev  # a cause of this result: the report and stored graph must see it
    return Hypothesis(0, ev.id, 0.0, [ev.id], [])
