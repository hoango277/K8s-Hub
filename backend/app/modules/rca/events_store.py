"""Kubernetes events in an analysis window — live ones and the history."""
# fmt: off

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.integrations.loki import client as loki
from app.modules.rca.snapshot import meta, parse_time

# What deploy/observability/alloy-values.yaml sets: this job name, and log_format = "json".
LOKI_JOB = "kubernetes-events"
MAX_LOKI_LINES = 2000


@dataclass(frozen=True)
class KEvent:
    at: datetime
    type: str  # Normal | Warning
    reason: str
    kind: str  # involved object kind: Pod, Deployment, Node…
    name: str
    namespace: str | None
    message: str
    count: int = 1
    source: str = "events"  # "events" (API) or "loki"
    first: datetime | None = None  # first occurrence

    @property
    def since(self) -> datetime:
        return self.first or self.at


def from_api(obj: dict[str, Any]) -> KEvent | None:
    involved = obj.get("involvedObject") or {}
    last, once, first = (parse_time(obj.get(k))
                         for k in ("lastTimestamp", "eventTime", "firstTimestamp"))
    at = last or once or first or parse_time(meta(obj).get("creationTimestamp"))
    if at is None:
        return None
    return KEvent(
        at, str(obj.get("type") or "Normal"), str(obj.get("reason") or ""),
        str(involved.get("kind") or ""), str(involved.get("name") or ""),
        involved.get("namespace") or meta(obj).get("namespace"),
        str(obj.get("message") or obj.get("note") or "").strip(), int(obj.get("count") or 1),
        first=first or once)


def from_loki(line: loki.LogLine) -> KEvent | None:
    """One event line shipped by Alloy."""
    try:
        f = json.loads(line.line)
    except ValueError:
        return None
    if not isinstance(f, dict) or not f.get("reason"):
        return None
    return KEvent(datetime.fromtimestamp(line.ts_ns / 1e9, tz=UTC), f.get("type") or "Normal",
                  f["reason"], f.get("kind") or "", f.get("name") or "",
                  line.labels.get("namespace"), f.get("msg") or "", int(f.get("count") or 1),
                  "loki")


async def in_window(namespaces: list[str] | None, start: datetime, end: datetime,
                    api_events: list[dict[str, Any]]) -> tuple[list[KEvent], list[str]]:
    """Events of `namespaces` (None = every namespace), plus node events, between start and end:
    the API's (kept for 1 hour only) and the history Alloy ships to Loki."""
    minutes = max(1, int((end - start).total_seconds() // 60) + 1)
    where = ".*" if namespaces is None else "|".join([*namespaces, ""])
    lines: list[loki.LogLine] = []
    warnings: list[str] = []

    async def history(labels: str, limit: int) -> list[loki.LogLine]:
        return await loki.query_range(f'{{job="{LOKI_JOB}"{labels}}}', minutes=minutes,
                                      limit=limit, end=end.timestamp())

    try:
        lines = await history(f', namespace=~"{where}"', MAX_LOKI_LINES)
        # "None for these namespaces" is normal; "none at all" means nothing ships them.
        if not lines and end - start > timedelta(hours=1) and not await history("", 1):
            warnings.append(
                "No Kubernetes events in Loki for this window: events older than 1 hour are "
                "unknown (is Alloy shipping them? see deploy/observability/alloy-values.yaml).")
    except loki.LokiError as exc:
        warnings.append(f"Event history from Loki unavailable: {exc}")

    # Kept when its span [first, last] overlaps the window; the same event from both counts once.
    found: list[KEvent] = []
    seen: set[tuple] = set()
    for e in [*map(from_api, api_events), *map(from_loki, lines)]:
        # Node events belong to no namespace (the API files them under "default").
        if (not e or e.since > end or e.at < start or not (
                namespaces is None or e.kind == "Node" or e.namespace in namespaces)):
            continue
        key = (e.namespace, e.kind, e.name, e.reason, e.at.replace(second=0, microsecond=0))
        if e.source == "loki" and key in seen:
            continue
        seen.add(key)
        found.append(e)
    return sorted(found, key=lambda e: e.at), warnings
