"""One RCA run, end to end.

    snapshot → topology → event history → detectors → causal graph → ranking
                                                   └ Multi-source BARO (baro.py) ┘
    (→ optional LLM verification + report, report.py)

`analyze()` is the deterministic part: no LLM, a few seconds. `execute_run()` wraps it for a stored
run and records each step in the row, so the page can replay progress after a reload. Runs are
asyncio tasks of the backend: `mark_interrupted()` fails those a restart cut off.
"""
# fmt: off
# isort: skip_file

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update

from app.core.config import get_settings
from app.core.telemetry import record_rca_run
from app.db.models.approval import Approval
from app.db.models.rca import RcaHypothesis, RcaRun
from app.db.session import get_sessionmaker
from app.modules.rca import baro, causality, events_store, ranking, snapshot, topology
from app.modules.rca.baro import ServiceRanking
from app.modules.rca.causality import CausalGraph
from app.modules.rca.combine import combine
from app.modules.rca.detectors import (Context, Found, changes, dependencies, logs, metrics, nodes,
                                       pods, traces, workloads)
from app.modules.rca.model import Entity, Event, Hypothesis
from app.modules.tools.guard import allowed_namespaces, check_namespace
from app.modules.tools.redact import redact_object

logger = logging.getLogger(__name__)

MAX_STORED_EVENTS = 300
MAX_STORED_DEPENDENCIES = 200
TARGET_KINDS = ("Workload", "Pod", "Service")
# Request-level anomalies: their start is when the requests stepped up (BARO's anomaly start).
REQUEST_ANOMALIES = ("LatencySpike", "ErrorRateSpike", "DownstreamErrors")
CLUSTER = "*"  # `rca_runs.namespace` of a whole-cluster diagnosis

StepCallback = Callable[[str, str, str], Awaitable[None]]


@dataclass
class Analysis:
    events: list[Event]
    graph: CausalGraph
    hypotheses: list[Hypothesis]
    warnings: list[str] = field(default_factory=list)
    scope: list[str] | None = None  # focus + its dependencies; None = all
    dependencies: list[dict[str, Any]] = field(default_factory=list)
    services: ServiceRanking | None = None  # BARO's ranking; None = not run

    def graph_json(self) -> dict[str, Any]:
        in_graph = self.graph.events
        # Graph events first, so a cut never drops what the ranking used.
        ordered = sorted(self.events, key=lambda e: (e.id not in in_graph, e.start))
        return {"events": [{**e.to_json(), "in_graph": e.id in in_graph}
                           for e in ordered[:MAX_STORED_EVENTS]],
                "edges": [asdict(e) for e in self.graph.edges], "seeds": self.graph.seeds,
                "namespaces": self.scope if self.scope is not None else [CLUSTER],
                "dependencies": self.dependencies[:MAX_STORED_DEPENDENCIES],
                "baro": self.services.to_json() if self.services else None}


def target_entity(namespace: str, kind: str | None, name: str | None) -> Entity | None:
    if not kind or not name:
        return None
    if kind not in TARGET_KINDS:
        raise ValueError(f"target kind must be one of {', '.join(TARGET_KINDS)}")
    return Entity(kind, namespace, name)


async def load_approvals(start: datetime, end: datetime) -> list[dict[str, Any]]:
    """Changes K8s-Hub itself applied in the window, in any namespace (the detector filters)."""
    query = select(Approval).where(Approval.executed_at.between(start, end),
                                   Approval.status.in_(("executed", "failed")))
    fields = ("id", "kind", "title", "namespace", "target", "status", "executed_at",
              "requested_by_email", "decided_by_email")
    async with get_sessionmaker()() as db:
        return [{f: getattr(r, f) for f in fields} for r in (await db.scalars(query)).all()]


async def _noop(_key: str, _label: str, _status: str) -> None:
    return None


def _focus(namespace: str | None) -> str | None:
    return None if namespace in (None, "", CLUSTER) else namespace


async def _rank_services(
        topo: topology.Topology, namespaces: set[str], start: datetime, end: datetime,
        hint: datetime | None = None) -> tuple[ServiceRanking | None, list[str]]:
    """BARO, never failing the diagnosis: without it the graph ranks alone."""
    try:
        return await baro.rank_services(topo, namespaces, start, end, hint=hint)
    except Exception as exc:
        logger.exception("BARO failed")
        return None, [f"Multi-source BARO could not rank the services: {exc}"[:300]]


async def _detect(ctx: Context, found: Found) -> None:
    for detector in (pods, workloads, nodes, changes):
        await detector.detect(ctx, found)
    # Independent queries to three backends; each catches its own failures and leaves a warning.
    await asyncio.gather(*(d.detect(ctx, found) for d in (metrics, logs, traces)))


async def analyze(namespace: str | None, *, end: datetime | None = None,
                  lookback_minutes: int | None = None, target_kind: str | None = None,
                  target_name: str | None = None, on_step: StepCallback = _noop) -> Analysis:
    """Diagnose `namespace` and the namespaces it depends on — or, with None or CLUSTER, the whole
    cluster. The seven steps below are the ones the page shows."""
    end = end or datetime.now(UTC)
    minutes = lookback_minutes or get_settings().RCA_LOOKBACK_MINUTES
    start = end - timedelta(minutes=minutes)
    focus, permitted = _focus(namespace), set(allowed_namespaces())
    target = target_entity(focus, target_kind, target_name) if focus else None
    if focus:
        check_namespace(focus)
    approvals: list[dict[str, Any]] = []
    found = Found()

    def reachable() -> set[str]:
        """The focus plus whatever its workloads call, two hops out, as far as permitted."""
        near = topo.dependency_namespaces({focus})
        return near & permitted if permitted else near

    async def collect(where: set[str] | None) -> Context:
        """What the detectors read, for these namespaces (None = all)."""
        kevents, problems = await events_store.in_window(
            sorted(where) if where is not None else None, start, end, snap.events)
        warnings.extend(problems)
        return Context(snap, topo, kevents, start, end, approvals, warnings, where)

    # 1. The cluster's resources and how they relate.
    await on_step("snapshot", "Reading the cluster", "running")
    snap = await snapshot.take()
    topo = topology.build(snap)
    read = f"Read {len(snap.pods)} pods in {len(snap.namespaces)} namespaces"
    await on_step("snapshot", read, "done")

    # 2. Which service calls which, hence which namespaces to look at.
    await on_step("dependencies", "Finding what talks to what", "running")
    problem = await dependencies.discover(topo, end, minutes)
    warnings = [*snap.warnings, *([problem] if problem else [])]
    scope = reachable() if focus else permitted or None
    names = ", ".join(sorted(scope)) if scope is not None else "the whole cluster"
    label = f"{len(topo.dependencies)} service dependencies; analysing {names}"
    await on_step("dependencies", label, "done")

    # 3. Kubernetes events, and the changes K8s-Hub itself made.
    await on_step("events", "Collecting Kubernetes events", "running")
    context = await collect(scope)
    try:
        approvals += await load_approvals(start, end)
    except Exception as exc:  # the DB being down must not stop a diagnosis
        logger.warning("RCA could not read approvals: %s", exc)
        warnings.append("Changes made through K8s-Hub could not be read.")
    await on_step("events", f"Collected {len(context.kevents)} Kubernetes events", "done")

    # 4. What went wrong or was changed, as typed events.
    looking = "Looking for anomalies in state, changes, metrics, logs, traces"
    await on_step("detect", looking, "running")
    await _detect(context, found)
    # Logs and traces may have revealed dependencies the configuration didn't name ("connection
    # refused to pg-rw.database…"): analyse those namespaces too.
    if focus and scope is not None and (extra := reachable() - scope):
        await _detect(await collect(extra), found)
        scope |= extra
    events = found.all()
    await on_step("detect", f"Found {len(events)} events", "done")

    # 5. Which services moved furthest from normal.
    services: ServiceRanking | None = None
    if focus and get_settings().RCA_BARO_ENABLED:
        await on_step("baro", "Ranking services with Multi-source BARO", "running")
        # When requests stepped up, as the detectors located it: BARO's own BOCPD rarely settles on
        # 15 s data (baro.py), so it runs after them.
        steps = (e.start for e in events if e.type in REQUEST_ANOMALIES and e.start >= start)
        services, problems = await _rank_services(topo, scope or {focus}, start, end,
                                                  min(steps, default=None))
        warnings += problems
        await on_step("baro", _baro_label(services), "done")

    # 6. Which event caused which.
    await on_step("graph", "Linking events with causal rules", "running")
    graph, problems = causality.build(events, topo, start, target=target,
                                      focus={focus} if focus else None)
    warnings += problems
    label = f"Linked {len(graph.events)} events with {len(graph.edges)} edges"
    await on_step("graph", label, "done")

    # 7. The root causes: every graph root, best first, then BARO's services pick from them.
    await on_step("rank", "Ranking root-cause candidates", "running")
    hypotheses = ranking.rank(graph, k=max(len(graph.events), 1))
    hypotheses = (combine(services, hypotheses, graph, topo, found, ranking.TOP_K)
                  if services else hypotheses[:ranking.TOP_K])
    await on_step("rank", f"Ranked {len(hypotheses)} candidates", "done")

    def in_scope(d: dict[str, Any]) -> bool:
        ends = f"{d['caller']} {d['callee']}"
        return scope is None or any(f"/{ns}/" in ends for ns in scope)

    return Analysis(  # found.all(): with the MetricAnomaly events combine may have added
        found.all(), graph, hypotheses, warnings, sorted(scope) if scope is not None else None,
        list(filter(in_scope, topo.dependencies_json())), services)


def _baro_label(services: ServiceRanking | None) -> str:
    if services is None:
        return "Multi-source BARO failed; ranking with the causal graph alone"
    if not services.services:
        return services.note or "Multi-source BARO ranked no service"
    return "Multi-source BARO ranked " + ", ".join(s.name for s in services.services[:3])


# --- stored runs ----------------------------------------------------------------------

# Strong references to running tasks: asyncio keeps only weak ones, and a garbage-collected task
# silently stops mid-run.
_tasks: set[asyncio.Task[Any]] = set()


def spawn(coro: Awaitable[Any]) -> asyncio.Task[Any]:
    task = asyncio.ensure_future(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


async def _update(run_id: uuid.UUID, **values: Any) -> None:
    async with get_sessionmaker()() as db:
        await db.execute(update(RcaRun).where(RcaRun.id == run_id).values(**values))
        await db.commit()


async def create_run(*, namespace: str | None, trigger: str, requested_by: uuid.UUID | None,
                     requested_by_email: str, target_kind: str | None = None,
                     target_name: str | None = None, lookback_minutes: int | None = None) -> RcaRun:
    """`namespace` None = the whole cluster (stored as CLUSTER); a target needs a namespace."""
    focus = _focus(namespace)
    if focus is None and target_name:
        raise ValueError("Pick a namespace to focus on a workload.")
    if focus is not None:
        target_entity(focus, target_kind, target_name)  # validate before storing
    end = datetime.now(UTC)
    minutes = lookback_minutes or get_settings().RCA_LOOKBACK_MINUTES
    run = RcaRun(id=uuid.uuid4(), trigger=trigger, requested_by=requested_by,
                 requested_by_email=requested_by_email, namespace=focus or CLUSTER,
                 target_kind=target_kind if target_name else None, target_name=target_name or None,
                 window_start=end - timedelta(minutes=minutes), window_end=end, status="pending",
                 steps=[], warnings=[], report_status="none")
    async with get_sessionmaker()() as db:
        db.add(run)
        await db.commit()
        await db.refresh(run)
        return run


async def execute_run(run_id: uuid.UUID, *, with_report: bool, provider: str | None = None,
                      model: str | None = None) -> None:
    """Analyse a stored run, save the result, then maybe write the AI report. Never raises."""
    async with get_sessionmaker()() as db:
        run = await db.get(RcaRun, run_id)
        if run is None:
            return
        run.status, run.started_at = "running", datetime.now(UTC)
        trigger, namespace = run.trigger, run.namespace
        window: dict[str, Any] = {
            "end": run.window_end,
            "lookback_minutes": int((run.window_end - run.window_start).total_seconds() // 60),
            "target_kind": run.target_kind, "target_name": run.target_name}
        await db.commit()

    steps: dict[str, dict[str, str]] = {}  # by key: a step that changes status keeps its place

    async def on_step(key: str, label: str, status: str) -> None:
        steps[key] = {"key": key, "label": label, "status": status}
        await _update(run_id, steps=list(steps.values()))

    started = time.perf_counter()
    try:
        analysis = await analyze(namespace, on_step=on_step, **window)
    except Exception as exc:
        logger.exception("RCA run %s failed", run_id)
        record_rca_run(trigger=trigger, outcome="error", seconds=time.perf_counter() - started)
        error = f"The analysis failed: {exc}"[:500]
        await _update(run_id, status="failed", error=error, finished_at=datetime.now(UTC))
        return
    record_rca_run(trigger=trigger, outcome="ok", seconds=time.perf_counter() - started)
    await _save_analysis(run_id, analysis)
    if with_report:
        from app.modules.rca import report  # LLM imports are heavy; load on demand

        await report.write_report(run_id, provider=provider, model=model)


async def _save_analysis(run_id: uuid.UUID, analysis: Analysis) -> None:
    async with get_sessionmaker()() as db:
        run = await db.get(RcaRun, run_id)
        if run is None:
            return
        run.graph = redact_object(analysis.graph_json())
        run.warnings = redact_object(analysis.warnings)
        db.add_all(RcaHypothesis(run_id=run_id, **asdict(h)) for h in analysis.hypotheses)
        run.status, run.finished_at = "completed", datetime.now(UTC)
        await db.commit()


async def mark_interrupted() -> int:
    """At startup: runs left running by a previous process will never finish."""
    async with get_sessionmaker()() as db:
        error = "The backend restarted during this analysis. Run it again."
        result = await db.execute(
            update(RcaRun).where(RcaRun.status.in_(("pending", "running")))
            .values(status="failed", error=error, finished_at=datetime.now(UTC)))
        await db.execute(update(RcaRun).where(RcaRun.report_status == "running")
                         .values(report_status="failed"))
        await db.commit()
        return result.rowcount or 0
