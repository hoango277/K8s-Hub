"""Rank root-cause candidates: Personalized PageRank from the symptoms back to the causes."""
# fmt: off

from __future__ import annotations

from collections import defaultdict
from typing import Any

import networkx as nx

from app.modules.rca.causality import CausalGraph
from app.modules.rca.model import EVENT_TYPES, CausalEdge, Event, Hypothesis

DAMPING = 0.85
ITERATIONS = 200  # networkx raises when it runs out; 0.85^200 is far below TOLERANCE
TOLERANCE = 1e-9
ROOT_BONUS = 1.3
TOP_K = 3
MAX_CHAIN = 7


def pagerank(graph: CausalGraph) -> dict[str, float]:
    """How often a random walker is on each event: networkx's Personalized PageRank.

    It walks from effect u to cause v, heavier edges more often; with probability 1 − DAMPING it
    starts again from a symptom. An event without a cause points at itself, so the walker stays
    there: networkx alone would send it back to the symptoms, and a root would lose its score.
    """
    walk = nx.DiGraph()
    walk.add_nodes_from(graph.events)
    walk.add_weighted_edges_from((e.effect, e.cause, e.weight) for e in graph.edges)
    walk.add_weighted_edges_from([(v, v, 1.0) for v in graph.events if not walk.out_degree(v)])
    seeds = [s for s in graph.seeds if s in graph.events] or list(graph.events)
    return nx.pagerank(walk, alpha=DAMPING, personalization=dict.fromkeys(seeds, 1.0),
                       max_iter=ITERATIONS,
                       tol=TOLERANCE / max(1, len(graph.events)))  # networkx multiplies it back


def _chain(graph: CausalGraph, root: str) -> tuple[list[str], list[str]]:
    """Heaviest path from `root` down (cause → effect) to a symptom; the longer one on a tie."""
    effects: dict[str, list[CausalEdge]] = defaultdict(list)
    for e in graph.edges:
        effects[e.cause].append(e)

    def best(weight: float, path: list[str], rules: list[str]) -> tuple:
        node, n = path[-1], len(path)
        if (node in graph.seeds and n > 1) or not effects[node] or n > MAX_CHAIN:
            return weight, n, path, rules
        ways = [best(weight * e.weight, [*path, e.effect], [*rules, e.rule])
                for e in effects[node] if e.effect not in path]  # there may be cycles (A→B, B→A)
        return max(ways, key=lambda way: way[:2], default=(-1.0, 1, [root], []))

    return best(1.0, [root], [])[2:]


def scores(graph: CausalGraph) -> dict[str, float]:
    """PageRank × prior of the event type × ROOT_BONUS for an event without a cause, as a share of
    the sum over all events."""
    has_cause, p = {e.effect for e in graph.edges}, pagerank(graph)
    product = {i: p[i] * ev.prior * (1.0 if i in has_cause else ROOT_BONUS)
               for i, ev in graph.events.items()}
    total = sum(product.values()) or 1.0
    return {i: v / total for i, v in product.items()}


def with_scores(stored: dict[str, Any] | None) -> dict[str, Any] | None:
    """The stored graph of a diagnosis plus the score of each event, which the page shows. They
    follow from the events and the edges, so they are worked out on opening and not stored."""
    if not stored:
        return stored
    drawn = [e for e in stored["events"] if e.get("in_graph") and e["type"] in EVENT_TYPES]
    events = {e["id"]: Event(e["id"], e["type"], e["entity"], e["start"], e["summary"],
                             attrs=e.get("attrs") or {}) for e in drawn}
    edges = [CausalEdge(**e) for e in stored["edges"] if {e["cause"], e["effect"]} <= events.keys()]
    return {**stored, "scores": scores(CausalGraph(events, edges, stored.get("seeds") or []))}


def rank(graph: CausalGraph, k: int = TOP_K) -> list[Hypothesis]:
    """Events without a cause of their own, best score first."""
    score, has_cause = scores(graph), {e.effect for e in graph.edges}

    def order(i: str) -> tuple:  # among (near-)equal scores: the earlier, then the larger step
        return -round(score[i], 6), graph.events[i].start, -(graph.events[i].rise or 0)

    roots = sorted([i for i in score if i not in has_cause] or score, key=order)
    return [Hypothesis(n, i, round(score[i], 4), *_chain(graph, i))
            for n, i in enumerate(roots[:k], start=1)]
