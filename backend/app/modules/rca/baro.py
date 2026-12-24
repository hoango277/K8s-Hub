"""Which services moved furthest from normal: Multi-source BARO, run with its authors' code.

    1. _metrics, _logs    read the last minutes from Prometheus and Loki
    2. _ask_baro          when did it start (bocpd)? what moved most since then (mmbaro)?
    3. rank_services      the two steps above, start to end

BARO works on a table: one row every 15 s, one column per workload and signal, named
"<namespace>/<workload>_<signal>", e.g. "shop/api_cpu". The algorithm itself is not ours: `bocpd`
(fse-baro), `log_series` and `mmbaro` (RCAEval) are called unchanged. combine.py merges the result
with the causal graph.
"""
# fmt: off

from __future__ import annotations

import asyncio
import math
from bisect import bisect_left
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.integrations.loki import client as loki
from app.integrations.prometheus import client as prom
from app.modules.rca.model import Entity
from app.modules.rca.topology import Topology, workload

STEP = 15  # seconds between two rows, as in RCAEval's data
MAX_MINUTES = 120
MAX_LOG_LINES = 150_000  # all lines or none: a sample would skew the counts
MIN_NORMAL_POINTS = 4  # rows needed before the anomaly, as in the authors' code
TOP_SERVICES = 5

SIGNAL_TEXT = {"cpu": "CPU usage", "mem": "memory working set", "latency-90": "p90 request latency",
               "error": "5xx responses per second"}
QUERIES = {  # {ns} = the namespaces. cpu and mem are per pod, the other two per Deployment.
    "cpu": 'sum by (namespace, pod) (rate(container_cpu_usage_seconds_total'
           '{namespace=~"{ns}", container!="", container!="POD"}[1m]))',
    "mem": 'sum by (namespace, pod) (container_memory_working_set_bytes'
           '{namespace=~"{ns}", container!="", container!="POD"})',
    "latency-90": 'histogram_quantile(0.9, sum by (k8s_namespace_name, k8s_deployment_name, le) '
                  '(rate(http_server_request_duration_seconds_bucket'
                  '{k8s_namespace_name=~"{ns}"}[1m])))',
    "error": 'sum by (k8s_namespace_name, k8s_deployment_name) '
             '(rate(http_server_request_duration_seconds_count'
             '{k8s_namespace_name=~"{ns}", http_response_status_code=~"5.."}[1m]))',
}

Columns = dict[str, dict[int, float]]  # {"shop/api_cpu": {time: value}}


@dataclass
class RankedService:
    rank: int
    namespace: str
    name: str
    column: str  # its best column
    signal: str  # fixed text, never cluster data
    template: str = ""  # of a log column: cluster data, evidence only

    @property
    def entity(self) -> Entity:
        return workload(self.namespace, self.name)

    @property
    def key(self) -> str:
        return f"{self.namespace}/{self.name}"


@dataclass
class ServiceRanking:
    anomaly_at: datetime | None
    services: list[RankedService] = field(default_factory=list)
    note: str = ""  # why nothing is ranked, when nothing is

    def to_json(self) -> dict[str, Any]:
        return {**asdict(self),
                "anomaly_at": self.anomaly_at.isoformat() if self.anomaly_at else None}


def workload_of_pod(topo: Topology, ns: str, pod: str) -> str | None:
    """ "shop/api" for a pod of the Deployment api."""
    owner = topo.pod_owner(topo.ensure_pod(ns, pod)) if ns and pod else None
    return f"{owner.namespace}/{owner.name}" if owner else None


async def _metrics(topo: Topology, ns: str, minutes: int, end: float) -> tuple[Columns, list[str]]:
    """The metric columns (the pods of a workload added up), and warnings."""
    results = await asyncio.gather(
        *(prom.query_range(q.replace("{ns}", ns), minutes=minutes, step_seconds=STEP, end=end)
          for q in QUERIES.values()), return_exceptions=True)
    columns: Columns = defaultdict(lambda: defaultdict(float))
    warnings = []
    for signal, result in zip(QUERIES, results, strict=True):
        if isinstance(result, BaseException):
            warnings.append(f"BARO could not read {SIGNAL_TEXT[signal]}: {result}")
            continue
        for series in result:
            labels = series["metric"]
            if "pod" in labels:
                service = workload_of_pod(topo, labels.get("namespace", ""), labels["pod"])
            else:
                names = labels.get("k8s_namespace_name"), labels.get("k8s_deployment_name")
                service = "/".join(names) if all(names) else None
            for time, value in series["values"] if service else ():
                if value != "NaN":
                    columns[f"{service}_{signal}"][int(float(time))] += float(value)
    return columns, warnings


async def _logs(topo: Topology, ns: str, minutes: int, end: float) -> tuple[list[dict], list[str]]:
    """Every pod log line as RCAEval wants it, or none and a warning why."""
    pods = f'{{namespace=~"{ns}", pod!=""}}'
    try:
        counts = await loki.metric_range(f"sum(count_over_time({pods}[{STEP}s]))", minutes=minutes,
                                         step_seconds=STEP, end=end)
        total = int(sum(float(v) for s in counts for _, v in s.get("values") or []))
        if total > MAX_LOG_LINES:
            return [], [f"BARO left logs out: {total} lines in the window (max {MAX_LOG_LINES})."]
        lines = await loki.lines_between(pods, start=end - minutes * 60, end=end,
                                         max_lines=MAX_LOG_LINES)
    except loki.LokiError as exc:
        return [], [f"BARO left logs out: {exc}"]
    rows = [{"timestamp": line.ts_ns, "message": line.line, "container_name": workload_of_pod(
        topo, line.labels.get("namespace", ""), line.labels.get("pod", ""))} for line in lines]
    return [r for r in rows if r["container_name"]], []


def _ask_baro(metrics: Columns, log_rows: list[dict], hint: float | None) -> ServiceRanking:
    """The authors' code on our table. Slow, so it runs in a thread."""
    import pandas as pd
    from baro.anomaly_detection import bocpd
    from RCAEval.convert.derive import log_series
    from RCAEval.e2e.baro import mmbaro

    times = sorted({t for column in metrics.values() for t in column})
    if len(times) < 2 * MIN_NORMAL_POINTS:
        return ServiceRanking(None, note="Not enough metric points for BARO.")
    table = pd.DataFrame({"time": times, **{name: [column.get(t) for t in times]
                                            for name, column in metrics.items()}})
    table = table.ffill().fillna(0)

    # When did it start? The earlier of BARO's first change point and what the detectors saw.
    try:
        starts = list(bocpd(table.drop(columns="time")))
    except ValueError:  # bocpd fails when no latency or error column ever changes
        starts = []
    if hint is not None:
        starts.append(bisect_left(times, hint))
    starts = [row for row in starts if MIN_NORMAL_POINTS <= row < len(times)]
    if not starts:
        return ServiceRanking(None, note="No anomaly start: BOCPD found no change point in latency "
                                         "or errors, and no detector saw requests step up.")
    anomaly_at = times[min(starts)]

    # Logs become columns too: how often each kind of line (template) appears.
    log_table, templates = pd.DataFrame({"time": times}), {}
    if log_rows:
        log_table, clusters, _ = log_series(pd.DataFrame(log_rows))
        for column in log_table.columns[1:]:
            service, number = column.rsplit("_", 1)
            text = str(clusters.get(number, {}).get("template", ""))
            templates[column] = text.removeprefix(f"{service}_")

    # What moved most? mmbaro keeps one row in 15, so give it one row per second.
    seconds = range(times[0], times[-1] + 1)
    per_second = table.set_index("time").reindex(seconds).ffill().reset_index()
    ranked = mmbaro({"metric": per_second, "logts": log_table}, inject_time=anomaly_at,
                    dataset="re2-ss")["ranks"]

    # Best first, so the first column of a service is its best one.
    best: dict[str, str] = {}
    for column in ranked:
        service = column.split("_", 1)[0]
        if "/" in service:
            best.setdefault(service, column)
    services = []
    for service, column in list(best.items())[:TOP_SERVICES]:
        signal = SIGNAL_TEXT.get(column.split("_", 1)[1], "count of one log template")
        services.append(RankedService(len(services) + 1, *service.split("/"), column, signal,
                                      templates.get(column, "")[:200]))
    return ServiceRanking(datetime.fromtimestamp(anomaly_at, UTC), services)


async def rank_services(topo: Topology, namespaces: set[str], start: datetime, end: datetime, *,
                        hint: datetime | None = None) -> tuple[ServiceRanking, list[str]]:
    """The ranking, and warnings. `hint`: when the detectors saw requests step up, if they did —
    BOCPD was built for one row per second and often finds nothing at 15 s."""
    minutes = max(1, min(MAX_MINUTES, math.ceil((end - start).total_seconds() / 60)))
    where = topo, "|".join(sorted(namespaces)), minutes, end.timestamp()
    (metrics, warnings), (log_rows, more) = await asyncio.gather(_metrics(*where), _logs(*where))
    ranking = await asyncio.to_thread(_ask_baro, metrics, log_rows,
                                      hint.timestamp() if hint else None)
    return ranking, [*warnings, *more]
