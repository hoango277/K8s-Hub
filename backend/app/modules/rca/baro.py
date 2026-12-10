"""Layer 1 of a diagnosis: WHICH SERVICE — Multi-source BARO, run with its authors' code.

A diagnosis has three layers (docs/ke-hoach/rca-baro.md):

1. which service is faulty: Multi-source BARO, a PUBLISHED algorithm run unchanged;
2. what happened to it in Kubernetes terms: the Groot-style event graph
   (causality.py, ranking.py), whose chains also give the fix;
3. checking and reporting: the LLM (report.py).

BARO (Pham, Ha, Zhang, "BARO: Robust Root Cause Analysis for Microservices via
Multivariate Bayesian Online Change Point Detection", FSE 2024, doi 10.1145/3660805):
  - multivariate BOCPD finds when the anomaly started;
  - RobustScorer ranks every time series by how far it moved after that moment,
    in units of its normal spread: (x - median) / IQR of the normal period.
Multi-source BARO (RCAEval, Pham et al., WWW 2025 Companion, doi
10.1145/3701716.3715290) scores log-template counts the same way, next to metrics.

The published functions are called as they are, never re-implemented:
  - baro.anomaly_detection.bocpd                 (package fse-baro 0.2.2)
  - RCAEval.e2e.baro.mmbaro                      (package RCAEval 1.12.3)
  - RCAEval.convert.derive.log_series            (Drain3 templates, 15 s bins)
This module only builds their inputs, in the format the authors used:
  - metrics every 15 s per workload, columns `<ns>/<workload>_<signal>`:
    `_cpu` (cores), `_mem` (bytes; mmbaro converts to MB), `_latency-90` (p90 of
    Beyla server requests, s), `_error` (5xx requests per second);
  - mmbaro expects metrics sampled EVERY SECOND and keeps one row in 15
    (`metric.iloc[::15]`); the 15 s table is spread over seconds by repeating each
    value, so after that step mmbaro sees exactly the 15 s points;
  - every log line of the namespaces in scope (Loki), container = `<ns>/<workload>`
    so templates stay within one service, as in the released datasets;
  - dataset="re2-ss": the authors' preprocessing for Sock Shop (constant columns
    dropped, memory in MB, traces not used).
The anomaly start is the FIRST change point BOCPD returns on the latency and error
columns, as BARO's own `reproduce_baro` uses it — skipping change points that would
leave fewer than 4 normal points (the floor of the authors' robust_scorer_dict) and
the one bocpd always reports at the very end of the series (an artifact: index n).
No change point means no anomaly: the diagnosis then relies on the graph alone.

The libraries (pandas, scikit-learn, matplotlib through fse-baro) are imported only
when a diagnosis runs, and the work runs in a thread: it is CPU-bound.
"""

from __future__ import annotations

import asyncio
import heapq
import logging
import math
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from app.integrations.loki import client as loki
from app.integrations.prometheus import client as prom
from app.modules.rca.causality import CausalGraph
from app.modules.rca.detectors import Found, hhmm
from app.modules.rca.model import Entity, Event, Hypothesis
from app.modules.rca.topology import Topology, workload

logger = logging.getLogger(__name__)

STEP = 15  # seconds: the resolution of RCAEval's multi-source data (logts bins, resampled metrics)
MAX_MINUTES = 120  # 480 points per series; a longer diagnosis window uses its last 2 hours
MAX_LOG_LINES = 150_000  # beyond this, logs are left out (all lines or none: a sample skews counts)
MIN_NORMAL_POINTS = 4
TOP_SERVICES = 5
MAX_TEMPLATE_CHARS = 200
DATASET = "re2-ss"

_SEL = 'namespace=~"{ns}", container!="", container!="POD"'
_BEYLA = 'http_server_request_duration_seconds{suffix}{{k8s_namespace_name=~"{ns}"{extra}}}'
_WL = "k8s_namespace_name, k8s_deployment_name"
# (signal, query, grouped by pod?) — pod series are summed per workload here.
QUERIES: tuple[tuple[str, str, bool], ...] = (
    ("cpu", f"sum by (namespace, pod) (rate(container_cpu_usage_seconds_total{{{_SEL}}}[1m]))",
     True),
    ("mem", f"sum by (namespace, pod) (container_memory_working_set_bytes{{{_SEL}}})", True),
    ("latency-90", "histogram_quantile(0.9, sum by (" + _WL + ", le) (rate("
     + _BEYLA.format(suffix="_bucket", ns="{ns}", extra="") + "[2m])))", False),
    ("error", f"sum by ({_WL}) (rate("
     + _BEYLA.format(suffix="_count", ns="{ns}", extra=', http_response_status_code=~"5.."')
     + "[2m]))", False),
)  # fmt: skip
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
    column: str  # its highest-ranked column, e.g. "sock-shop/carts_cpu"
    signal: str  # what that column measures (fixed text, never cluster data)
    # The Drain3 template of a log column. Cluster data — a workload controls its
    # own log lines — so it only travels as evidence, which the report wraps as
    # untrusted, never in a summary.
    template: str = ""

    @property
    def entity(self) -> Entity:
        return workload(self.namespace, self.name)

    def to_json(self) -> dict[str, Any]:
        return {"rank": self.rank, "namespace": self.namespace, "name": self.name,
                "column": self.column, "signal": self.signal,
                "template": self.template}  # fmt: skip


@dataclass
class ServiceRanking:
    anomaly_at: datetime | None
    services: list[RankedService] = field(default_factory=list)
    columns: dict[str, int] = field(default_factory=dict)  # {"metrics": n, "logs": m}
    note: str = ""  # why nothing is ranked, when nothing is

    def to_json(self) -> dict[str, Any]:
        return {
            "method": "Multi-source BARO (fse-baro 0.2.2 bocpd, RCAEval 1.12.3 mmbaro)",
            "anomaly_at": self.anomaly_at.isoformat() if self.anomaly_at else None,
            "services": [s.to_json() for s in self.services],
            "columns": self.columns,
            "note": self.note,
        }


def service_of(column: str) -> str:
    """`<ns>/<workload>` of a column: names are DNS-1123, so they hold no "_"."""
    return column.split("_", 1)[0]


# --- inputs -----------------------------------------------------------------------------


async def _metrics(
    topo: Topology, ns_regex: str, minutes: int, end: float
) -> tuple[dict[str, dict[int, float]], list[str]]:
    """{column: {unix_ts: value}} per workload, plus warnings."""
    results = await asyncio.gather(
        *(prom.query_range(q.replace("{ns}", ns_regex), minutes=minutes, step_seconds=STEP,
                           end=end) for _, q, _ in QUERIES),
        return_exceptions=True,
    )  # fmt: skip
    columns: dict[str, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    warnings: list[str] = []
    for (signal, _, by_pod), result in zip(QUERIES, results, strict=True):
        if isinstance(result, BaseException):
            warnings.append(f"BARO could not read {SIGNAL_TEXT[signal]}: {result}")
            continue
        for s in result:
            labels = s.get("metric") or {}
            if by_pod:
                pod = topo.ensure_pod(labels.get("namespace", ""), labels.get("pod", ""))
                owner = topo.pod_owner(pod)
                if owner is None:
                    continue
                key = f"{owner.namespace}/{owner.name}"
            else:
                ns, name = labels.get("k8s_namespace_name"), labels.get("k8s_deployment_name")
                if not ns or not name:
                    continue
                key = f"{ns}/{name}"
            column = columns[f"{key}_{signal}"]
            for ts, value in s.get("values") or []:
                v = float(value)
                if not math.isnan(v):
                    column[int(float(ts))] += v
    return {c: dict(v) for c, v in columns.items()}, warnings


async def _logs(
    topo: Topology, ns_regex: str, minutes: int, end: float
) -> tuple[list[dict[str, Any]], str | None]:
    """Every log line in the window as rows for log_series, or a reason to skip.

    Counted first (cheap, a metric query), so a busy namespace is not paged through
    only to be dropped at MAX_LOG_LINES. Pod logs only: Kubernetes events also live
    in Loki (job="kubernetes-events") but carry no `pod` label.
    """
    selector = f'{{namespace=~"{ns_regex}", pod!=""}}'
    try:
        counts = await loki.metric_range(
            f"sum(count_over_time({selector}[{STEP}s]))",
            minutes=minutes, step_seconds=STEP, end=end,
        )  # fmt: skip
        total = sum(float(v) for s in counts for _, v in s.get("values") or [])
        if total > MAX_LOG_LINES:
            return [], (
                f"BARO left logs out: {int(total)} lines in the window (more than "
                f"{MAX_LOG_LINES}); a shorter window keeps them."
            )
        lines = await loki.lines_between(
            selector, start=end - minutes * 60, end=end, max_lines=MAX_LOG_LINES
        )
    except loki.LokiError as exc:
        return [], f"BARO left logs out: {exc}"
    rows = []
    for line in lines:
        ns, pod_name = line.labels.get("namespace", ""), line.labels.get("pod", "")
        owner = topo.pod_owner(topo.ensure_pod(ns, pod_name)) if ns and pod_name else None
        if owner is None:
            continue
        rows.append({"timestamp": line.ts_ns, "container_name": f"{owner.namespace}/{owner.name}",
                     "message": line.line})  # fmt: skip
    return rows, None


# --- the authors' code ----------------------------------------------------------------


def _moves(columns: list[str], distinct: Any) -> bool:
    """Whether bocpd has a series to watch: it keeps the latency and error columns
    (all columns when there are none), skips queue-master and rabbitmq, then drops
    constant ones — and fails on an empty table. Flat everywhere = no anomaly."""
    watched = [
        c for c in columns
        if ("latency" in c or "_error" in c) and "queue-master" not in c and "rabbitmq_" not in c
    ] or columns  # fmt: skip
    return any(distinct[c] > 1 for c in watched)


def _run(
    grid: list[int], metrics: dict[str, dict[int, float]], log_rows: list[dict[str, Any]]
) -> tuple[int | None, list[str], dict[str, str], int]:
    """(anomaly start, ranked columns, log template per column, log columns)."""
    import pandas as pd
    from baro.anomaly_detection import bocpd
    from RCAEval.convert.derive import log_series
    from RCAEval.e2e.baro import mmbaro

    frame = pd.DataFrame(
        {"time": grid, **{c: [v.get(t) for t in grid] for c, v in metrics.items()}}
    )
    frame = frame.ffill().fillna(0)  # as BARO's bocpd does; a 5xx series exists only once 5xx exist
    series = frame.drop(columns=["time"])
    if not _moves(list(series.columns), series.nunique()):
        return None, [], {}, 0
    change_points = bocpd(series)
    # bocpd also reports len(series): the end of its run-length table, not a change.
    start = next((i for i in change_points if MIN_NORMAL_POINTS <= i < len(grid)), None)
    if start is None:
        return None, [], {}, 0
    inject_time = grid[start]

    templates: dict[str, str] = {}
    logts = pd.DataFrame({"time": grid})
    if log_rows:
        logts, cluster_info, _ = log_series(pd.DataFrame(log_rows))
        for column in logts.columns:
            if column != "time":
                container, cid = column.rsplit("_", 1)
                template = str(cluster_info.get(cid, {}).get("template", ""))
                # Drain3 mined "<container>_<message>" (templates stay per service).
                templates[column] = template.removeprefix(f"{container}_")
    per_second = frame.set_index("time").reindex(range(grid[0], grid[-1] + 1)).ffill().reset_index()
    out = mmbaro({"metric": per_second, "logts": logts}, inject_time=inject_time, dataset=DATASET)
    return inject_time, list(out["ranks"]), templates, len(logts.columns) - 1


async def rank_services(
    topo: Topology, namespaces: set[str], start: datetime, end: datetime
) -> tuple[ServiceRanking, list[str]]:
    """Multi-source BARO over the workloads of `namespaces` in [start, end]."""
    minutes = max(1, min(MAX_MINUTES, math.ceil((end - start).total_seconds() / 60)))
    ns_regex = "|".join(sorted(namespaces))
    (metrics, warnings), (log_rows, log_note) = await asyncio.gather(
        _metrics(topo, ns_regex, minutes, end.timestamp()),
        _logs(topo, ns_regex, minutes, end.timestamp()),
    )
    if log_note:
        warnings.append(log_note)
    grid = sorted({ts for column in metrics.values() for ts in column})
    if len(grid) < 2 * MIN_NORMAL_POINTS:
        return ServiceRanking(None, note="Not enough metric points for BARO."), warnings

    inject, ranks, templates, log_columns = await asyncio.to_thread(_run, grid, metrics, log_rows)
    ranking = ServiceRanking(
        datetime.fromtimestamp(inject, UTC) if inject is not None else None,
        columns={"metrics": len(metrics), "logs": log_columns},
    )
    if inject is None:
        ranking.note = "BOCPD found no change point in latency or errors: no anomaly to rank."
        return ranking, warnings
    seen: set[str] = set()
    for column in ranks:
        key = service_of(column)
        if key in seen or "/" not in key:
            continue
        seen.add(key)
        ns, name = key.split("/", 1)
        suffix = column.split("_", 1)[1]
        if suffix in SIGNAL_TEXT:
            svc = RankedService(len(seen), ns, name, column, SIGNAL_TEXT[suffix])
        else:
            svc = RankedService(len(seen), ns, name, column, "count of one log template",
                                templates.get(column, "")[:MAX_TEMPLATE_CHARS])  # fmt: skip
        ranking.services.append(svc)
        if len(seen) == TOP_SERVICES:
            break
    return ranking, warnings


# --- layer 1 + layer 2 -----------------------------------------------------------------


def _paths(graph: CausalGraph, root: str) -> dict[str, tuple[float, list[str], list[str]]]:
    """Heaviest path (product of rule weights) from `root` to every event below it.

    Weights are in (0, 1], so this is Dijkstra on -log(weight): exact, and bounded
    on a dense graph where trying every path would not be.
    """
    effects: dict[str, list[Any]] = defaultdict(list)
    for e in graph.edges:
        if e.weight > 0:
            effects[e.cause].append(e)
    best: dict[str, tuple[float, list[str], list[str]]] = {}
    heap: list[tuple[float, int, str, list[str], list[str]]] = [(0.0, 0, root, [root], [])]
    tie = 0
    while heap:
        cost, _, node, path, rules = heapq.heappop(heap)
        if node in best:
            continue
        best[node] = (math.exp(-cost), path, rules)
        for e in effects.get(node, []):
            if e.effect not in best:
                tie += 1
                heapq.heappush(heap, (cost - math.log(e.weight), tie, e.effect,
                                      [*path, e.effect], [*rules, e.rule]))  # fmt: skip
    return best


def _service(topo: Topology, entity: Entity) -> str | None:
    if entity.kind == "Workload":
        return f"{entity.namespace}/{entity.name}"
    if entity.kind == "Pod":
        owner = topo.pod_owner(entity)
        return f"{owner.namespace}/{owner.name}" if owner else None
    if entity.kind == "Service":
        backing = topo.related(entity, "backend_workloads")
        return next((f"{w.namespace}/{w.name}" for w in sorted(backing, key=lambda w: w.key)), None)
    return None


def combine(
    ranking: ServiceRanking,
    candidates: list[Hypothesis],
    graph: CausalGraph,
    topo: Topology,
    found: Found,
    k: int,
) -> list[Hypothesis]:
    """Top `k` causes: services in BARO's order, each explained by the graph.

    For each ranked service, the best graph root (graph order) that EXPLAINS the
    service — the root itself is on it, or an event of it lies below the root: BARO
    may rank the front-end first (its errors moved most) while PodNotReady(carts) →
    … → ErrorRateSpike(front-end) names the cause; the chain shown is then the
    heaviest path down to the front-end. A service the causes picked so far already
    explain adds nothing (carts after that chain); one no
    root explains becomes a MetricAnomaly event with BARO's column as evidence. Free
    places go to the remaining graph roots: Kubernetes causes that leave no trace in
    metrics or logs (a bad image while the old pod still serves).

    A MetricAnomaly event joins `graph.events`: it is a cause of this result, with no
    edge (no rule explains it), and the report and the stored graph must find it.
    """
    # What each root explains: every event below it, not only its heaviest chain
    # (that one stops at the first symptom, e.g. LatencySpike(api) before front-end).
    paths = {h.event_id: _paths(graph, h.event_id) for h in candidates}
    touched: dict[str, dict[str, list[str]]] = {}  # root → service → events of it below
    for h in candidates:
        touched[h.event_id] = defaultdict(list)
        for e in paths[h.event_id]:
            if e in graph.events and (s := _service(topo, graph.events[e].entity)):
                touched[h.event_id][s].append(e)
    out: list[Hypothesis] = []
    used: set[str] = set()
    for svc in ranking.services:
        if len(out) == k:
            break
        key = f"{svc.namespace}/{svc.name}"
        pick = next(
            (h for h in candidates if h.event_id not in used and key in touched[h.event_id]), None
        )
        if pick is not None and not any(e in touched[pick.event_id][key] for e in pick.chain):
            # Show the way to the service BARO ranked: the heaviest path to one of its events.
            _, chain, rules = max(
                (paths[pick.event_id][e] for e in touched[pick.event_id][key]),
                key=lambda p: (p[0], -len(p[1])),
            )
            pick = replace(pick, chain=chain, rules=rules)
        if pick is None and any(key in touched.get(h.event_id, {}) for h in out):
            continue
        if pick is None:
            at = ranking.anomaly_at or datetime.now(UTC)
            evidence = [("baro", f"{svc.column} ({svc.signal}) moved furthest from its normal "
                         f"level after {hhmm(at)} (BOCPD change point); BARO rank {svc.rank}",
                         at)]  # fmt: skip
            if svc.template:
                evidence.append(("baro", f"Log template: {svc.template}", at))
            ev: Event = found.add(
                "MetricAnomaly", svc.entity, at,
                f"Ranked #{svc.rank} by Multi-source BARO: {svc.signal}",
                evidence=evidence, baro_rank=svc.rank, column=svc.column,
            )  # fmt: skip
            graph.events[ev.id] = ev
            pick = Hypothesis(0, ev.id, 0.0, [ev.id], [])
        used.add(pick.event_id)
        out.append(pick)
    for h in candidates:
        if len(out) == k:
            break
        if h.event_id not in used:
            used.add(h.event_id)
            out.append(h)
    return [replace(h, rank=i) for i, h in enumerate(out, start=1)]


__all__ = ["RankedService", "ServiceRanking", "combine", "rank_services", "service_of"]
