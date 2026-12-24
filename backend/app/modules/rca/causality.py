"""Build the Event Causality Graph (Groot's ECG): walk back from the symptoms, rule by rule."""
# fmt: off

from __future__ import annotations

import math
from collections import defaultdict, deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime

from app.modules.rca.model import CausalEdge, Entity, Event
from app.modules.rca.rules import SLACK, Rule, rules_for
from app.modules.rca.topology import Topology

MAX_DEPTH = 5
MAX_NODES = 200
ONGOING_FACTOR = 0.6
MIN_PROXIMITY = 0.3


@dataclass
class CausalGraph:
    events: dict[str, Event]  # every event reached (seeds included)
    edges: list[CausalEdge] = field(default_factory=list)
    seeds: list[str] = field(default_factory=list)


def is_symptom(event: Event) -> bool:
    """Something visibly failing, where the backward walk starts."""
    category = event.kind.category
    return category in ("symptom", "dependency") or (category == "state"
                                                     and event.severity == "critical")


def edge_weight(rule: Rule, cause: Event, effect: Event, window_start: datetime) -> float | None:
    """How sure we are that `cause` led to `effect`; None when it can't have:

    rule weight × closeness in time (× ONGOING_FACTOR).
    """
    lag, max_lag = (effect.start - cause.start).total_seconds(), rule.max_lag.total_seconds()
    began_after = lag < -SLACK.total_seconds()
    too_old = lag > max_lag
    already_over = cause.end is not None and effect.start - cause.end > SLACK
    ongoing = effect.start <= window_start  # began before the window: the order is unknown
    if not ongoing and (began_after or too_old or already_over):
        return None
    if rule.when is not None and not rule.when(cause, effect):
        return None
    closeness = max(MIN_PROXIMITY, math.exp(-max(lag, 0) / max_lag))
    return rule.weight * closeness * (ONGOING_FACTOR if ongoing else 1)


def related_to_target(topo: Topology, target: Entity) -> set[str]:
    """Entity keys that count as "the target": itself, its pods, its services, its owner."""
    relations = ("pods", "backed_by", "owner", "backend_workloads", "backends")
    return {target.key} | {e.key for r in relations for e in topo.related(target, r)}


def _starting_points(events: list[Event], topo: Topology, target: Entity | None,
                     focus: set[str] | None) -> tuple[list[Event], list[str]]:
    """The symptoms to explain: those of what was asked about, else every one (with a warning)."""
    symptoms = asked = [e for e in events if is_symptom(e)]
    warnings, where, instead = [], "", ""
    if target is not None:
        keys = related_to_target(topo, target)
        asked = [e for e in symptoms if e.entity.key in keys]
        where, instead = f"on {target.label()} in the window", "every symptom in the namespace"
    elif focus is not None:
        asked = [e for e in symptoms if e.entity.namespace in focus]
        where, instead = f"in {', '.join(sorted(focus))}", "the symptoms of its dependencies"
    if not asked and (symptoms or target is not None):
        warnings.append(f"No symptom found {where}; analysing {instead} instead.")
    if not symptoms and events:
        # Nothing user-visible is wrong, but something may still be (an OOM that recovered).
        warnings.append(
            "No symptom (crash, unavailable replicas, errors…) was detected in the window. The "
            "candidates are recent changes and resource states, not explanations of a failure.")
    return asked or symptoms or events, warnings


def build(events: list[Event], topo: Topology, window_start: datetime, *,
          target: Entity | None = None, focus: set[str] | None = None,
          ) -> tuple[CausalGraph, list[str]]:
    """The causal graph, plus warnings for the report.

    1. Start from the symptoms.
    2. For each event, ask the rules what could have caused it, and look for such events on the
       resources related to it.
    3. Link the ones whose timing fits, then do the same for those causes.
    """
    symptoms, warnings = _starting_points(events, topo, target, focus)
    graph = CausalGraph({e.id: e for e in symptoms}, seeds=[e.id for e in symptoms])
    by_place: dict[tuple[str, str], list[Event]] = defaultdict(list)
    for e in events:
        by_place[e.type, e.entity.key].append(e)

    def possible_causes(effect: Event) -> Iterator[tuple[Rule, Event]]:
        for rule in rules_for(effect.type):
            for entity in topo.related(effect.entity, rule.relation):
                for cause in by_place.get((rule.cause, entity.key), ()):
                    yield rule, cause

    linked: set[tuple[str, str]] = set()
    full = False
    queue = deque((e, 0) for e in symptoms)
    while queue:
        effect, depth = queue.popleft()
        if depth >= MAX_DEPTH:
            continue
        for rule, cause in possible_causes(effect):
            if cause.id == effect.id or (cause.id, effect.id) in linked:
                continue
            weight = edge_weight(rule, cause, effect, window_start)
            if weight is None:
                continue
            if cause.id not in graph.events:
                if len(graph.events) >= MAX_NODES:
                    full = True
                    continue
                graph.events[cause.id] = cause
                queue.append((cause, depth + 1))
            linked.add((cause.id, effect.id))
            graph.edges.append(CausalEdge(cause.id, effect.id, rule.id, round(weight, 4), rule.why))
    if full:
        warnings.append(f"The causal graph was cut at {MAX_NODES} events.")
    return graph, warnings
