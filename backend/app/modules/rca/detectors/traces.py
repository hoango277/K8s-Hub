"""Errors that cross a service boundary, and "who calls whom", from Tempo — across namespaces."""
# fmt: off

from __future__ import annotations

from collections import defaultdict

from app.integrations.tempo import client as tempo
from app.modules.rca.detectors import Context, Found, from_unix, hhmm
from app.modules.rca.model import Entity

MAX_ERROR_TRACES = 8
MAX_SAMPLE_TRACES = 4


async def _traces(ctx: Context, only_errors: bool, limit: int) -> list[list[tempo.Span]]:
    scope = ctx.scope if ctx.namespaces is not None else None
    hits = await tempo.search_traces(
        tempo.build_query(namespaces=scope, only_errors=only_errors), limit=limit,
        since_seconds=int((ctx.end - ctx.start).total_seconds()), end=ctx.end.timestamp())
    traces = [await tempo.get_trace(hit.trace_id) or [] for hit in hits[:limit]]
    return [[s for s in t if scope is None or s.namespace in scope] for t in traces]


def _workload_of(ctx: Context, span: tempo.Span) -> Entity | None:
    """The workload a span's service runs as, in the span's own namespace."""
    return next((w for w in map(ctx.topo.entities.__getitem__, ctx.topo.template_labels)
                 if w.name == span.service and span.namespace in (None, w.namespace)), None)


async def detect(ctx: Context, found: Found) -> None:
    try:
        traces = await _traces(ctx, True, MAX_ERROR_TRACES)
        traces += await _traces(ctx, False, MAX_SAMPLE_TRACES)
    except (tempo.TempoError, ValueError) as exc:
        ctx.warnings.append(f"Traces unavailable (Tempo): {exc}")
        return

    failed: dict[Entity, list[tuple[Entity, tempo.Span]]] = defaultdict(list)
    for spans in traces:
        by_id = {s.span_id: s for s in spans}
        for s in spans:
            parent = by_id.get(s.parent_id)
            if parent is None or (parent.service, parent.namespace) == (s.service, s.namespace):
                continue
            caller, callee = _workload_of(ctx, parent), _workload_of(ctx, s)
            if caller and callee:
                ctx.topo.add_dependency(caller, callee, "trace")
                if s.error and ctx.in_scope(callee.namespace):
                    failed[callee].append((caller, s))

    for callee, calls in failed.items():
        at = from_unix(min(s.start_ns for _, s in calls) / 1e9)
        callers = sorted({c.label() for c, _ in calls})
        by, messages = ", ".join(callers), sorted({s.error_message or s.name for _, s in calls})
        found.add("DownstreamErrors", callee, at,
                  f"Calls from {by} to {callee.name} failed ({len(calls)} spans)",
                  ("tempo", f"{len(calls)} failed span(s) in {callee.label()} called by {by}, "
                   f"first at {hhmm(at)}", at),
                  *[("tempo", f"{callee.name}: {m}", None) for m in messages[:2]], callers=callers)
