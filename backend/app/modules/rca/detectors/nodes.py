"""Node health and capacity: not ready, under pressure, cordoned, full (by REQUESTS, not usage)."""
# fmt: off

from __future__ import annotations

from collections import defaultdict

from app.integrations.prometheus import client as prom
from app.modules.rca.detectors import Context, Found, condition, kevent_evidence
from app.modules.rca.model import Entity
from app.modules.rca.snapshot import meta, parse_time, spec_of

SATURATED_SHARE = 0.95
_REQUESTED = ('sum by (node) (kube_pod_container_resource_requests{{resource="{res}"}})'
              ' / sum by (node) (kube_node_status_allocatable{{resource="{res}"}})')
_REASON_TYPES = {"NodeNotReady": "NodeNotReady", "NodeNotSchedulable": "NodeCordon",
                 "NodeHasInsufficientMemory": "NodePressure", "NodeHasDiskPressure": "NodePressure",
                 "NodeHasInsufficientPID": "NodePressure", "EvictionThresholdMet": "NodePressure"}


def _conditions(ctx: Context, found: Found) -> None:
    for node in ctx.snap.nodes:
        name, spec, ready = meta(node)["name"], spec_of(node), condition(node, "Ready")
        n = Entity("Node", None, name)
        if ready and ready.get("status") != "True":
            at = ctx.time(ready.get("lastTransitionTime"))
            found.add("NodeNotReady", n, at, f"Node {name} is not ready",
                      ("k8s", f"Ready={ready.get('status')}: {ready.get('message', '')}", at))
        for type_ in ("MemoryPressure", "DiskPressure", "PIDPressure"):
            c = condition(node, type_)
            if c.get("status") == "True":
                at = ctx.time(c.get("lastTransitionTime"))
                found.add("NodePressure", n, at, f"Node {name} reports {type_}",
                          ("k8s", f"{type_}=True since {at:%H:%M}: {c.get('message', '')}", at),
                          pressure=type_)
        if spec.get("unschedulable"):
            since = parse_time(next((t.get("timeAdded") for t in spec.get("taints") or []
                                     if t.get("key") == "node.kubernetes.io/unschedulable"), None))
            if since is None or ctx.in_window(since):
                found.add("NodeCordon", n, since or ctx.start, f"Node {name} is cordoned",
                          ("k8s", f"spec.unschedulable=true (since {since or 'unknown'})", since))


def _node_events(ctx: Context, found: Found) -> None:
    groups = defaultdict(list)
    for e in ctx.kevents:
        if e.kind == "Node" and e.reason in _REASON_TYPES:
            groups[e.name, _REASON_TYPES[e.reason]].append(e)
    for (name, type_), events in groups.items():
        found.add(type_, Entity("Node", None, name), ctx.since(events),
                  f"Node {name}: {events[-1].reason}", *kevent_evidence(events))


async def _saturation(ctx: Context, found: Found) -> None:
    for res in ("cpu", "memory"):
        for row in await prom.query(_REQUESTED.format(res=res), at=ctx.end.timestamp()):
            name, share = (row.get("metric") or {}).get("node"), float(row["value"][1])
            if name and share >= SATURATED_SHARE:
                # A state, not a moment: it held for the whole window.
                found.add("NodeSaturated", Entity("Node", None, name), ctx.start,
                          f"Node {name} has {share:.0%} of its {res} already requested",
                          ("prometheus", f"{res} requests / allocatable on {name} = {share:.0%}",
                           ctx.end), **{f"{res}_requested": round(share, 3)})


async def detect(ctx: Context, found: Found) -> None:
    _conditions(ctx, found)
    _node_events(ctx, found)
    try:
        await _saturation(ctx, found)
    except prom.PrometheusError as exc:
        ctx.warnings.append(f"Node capacity unknown (Prometheus): {exc}")
