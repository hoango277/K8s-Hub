"""The final causes: the graph knows WHAT happened, BARO knows WHICH services moved most."""
# fmt: off

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import replace
from datetime import UTC, datetime

from app.modules.rca.baro import RankedService, ServiceRanking, workload_of_pod
from app.modules.rca.causality import CausalGraph
from app.modules.rca.detectors import Found, hhmm
from app.modules.rca.model import Entity, Hypothesis
from app.modules.rca.topology import Topology


def combine(ranking: ServiceRanking, candidates: list[Hypothesis], graph: CausalGraph,
            topo: Topology, found: Found, k: int) -> list[Hypothesis]:
    """Top `k` causes, in this order:

    1. causes from the graph that explain a service BARO ranked (and that none before explains);
    2. the other causes from the graph: BARO can't see a pod that is down, it has no metrics;
    3. services BARO ranked that no cause explains, each as a MetricAnomaly event.
    """
    service = {i: _service(topo, event.entity) for i, event in graph.events.items()}
    first, others = [], []
    explained: set[str | None] = set()  # by the causes in `first`
    explainable: set[str | None] = set()  # by any cause
    for h in candidates:
        chains = _chains_from(graph, h.event_id)
        mine = {service.get(e) for e in chains}
        explainable |= mine
        new = [s.key for s in ranking.services if s.key in mine - explained]
        if not new:
            others.append(h)
            continue
        explained |= mine
        if new[0] not in {service.get(e) for e in h.chain}:
            # Show the shortest way down to that service instead.
            ways = [way for e, way in chains.items() if service.get(e) == new[0]]
            chain, rules = min(ways, key=lambda way: len(way[0]))
            h = replace(h, chain=chain, rules=rules)
        first.append(h)
    out = [*first, *others][:k]
    unexplained = [s for s in ranking.services if s.key not in explainable]
    out += [_anomaly(s, ranking.anomaly_at, graph, found) for s in unexplained[: k - len(out)]]
    return [replace(h, rank=i) for i, h in enumerate(out, start=1)]


def _service(topo: Topology, entity: Entity) -> str | None:
    """The workload an event is about, as "namespace/name"."""
    if entity.kind == "Workload":
        return f"{entity.namespace}/{entity.name}"
    if entity.kind == "Pod":
        return workload_of_pod(topo, entity.namespace or "", entity.name)
    if entity.kind == "Service":
        behind = sorted(topo.related(entity, "backend_workloads"), key=lambda w: w.key)
        return f"{behind[0].namespace}/{behind[0].name}" if behind else None
    return None


def _chains_from(graph: CausalGraph, root: str) -> dict[str, tuple[list[str], list[str]]]:
    """Everything `root` led to, each with the shortest chain (events, rules) from it."""
    effects = defaultdict(list)
    for edge in graph.edges:
        effects[edge.cause].append(edge)
    chains = {root: ([root], [])}
    queue = deque([root])
    while queue:
        cause = queue.popleft()
        events, rules = chains[cause]
        for edge in effects[cause]:
            if edge.effect not in chains:
                chains[edge.effect] = ([*events, edge.effect], [*rules, edge.rule])
                queue.append(edge.effect)
    return chains


def _anomaly(svc: RankedService, at: datetime | None, graph: CausalGraph,
             found: Found) -> Hypothesis:
    at = at or datetime.now(UTC)
    evidence = [("baro", f"{svc.column} ({svc.signal}) moved furthest from normal after "
                 f"{hhmm(at)}; BARO rank {svc.rank}", at)]
    if svc.template:
        evidence.append(("baro", f"Log template: {svc.template}", at))
    event = found.add("MetricAnomaly", svc.entity, at,
                      f"Ranked #{svc.rank} by Multi-source BARO: {svc.signal}", *evidence,
                      baro_rank=svc.rank, column=svc.column)
    graph.events[event.id] = event  # the report and the stored graph must see it
    return Hypothesis(0, event.id, 0.0, [event.id], [])
