"""Event detectors: turn cluster state and telemetry into Groot-style EVENTS."""
# fmt: off

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from statistics import correlation, linear_regression, median
from typing import Any

from app.modules.rca.events_store import KEvent
from app.modules.rca.model import EVENT_TYPES, Entity, Event, Evidence, Severity
from app.modules.rca.snapshot import Snapshot, meta, parse_time, status_of
from app.modules.rca.topology import Topology

MAX_EVIDENCE_PER_EVENT = 5
_CRITICAL = {"CrashLoop", "ImagePullError", "ContainerConfigError", "OOMKilled", "Unschedulable",
             "RolloutStuck", "ServiceNoEndpoints", "PvcPending", "NodeNotReady", "NodePressure"}
Points = Sequence[tuple[float, float]]  # (unix time, value)
Step = tuple[int, float, float]  # (index where the series steps up, level before, level after)
Quote = tuple[str, str, datetime | None]  # one piece of evidence: (source, text, when)


@dataclass
class Context:
    snap: Snapshot
    topo: Topology
    kevents: list[KEvent]
    start: datetime
    end: datetime
    approvals: list[dict[str, Any]] = field(default_factory=list)  # pipeline.load_approvals
    warnings: list[str] = field(default_factory=list)
    namespaces: set[str] | None = None  # to analyse; None = the whole cluster

    def in_scope(self, namespace: str | None) -> bool:
        return self.namespaces is None or namespace in self.namespaces

    def objects(self, attr: str) -> list[dict[str, Any]]:
        """Snapshot objects of one kind (`pods`, `deployments`…) inside the scope."""
        return [o for o in getattr(self.snap, attr) if self.in_scope(meta(o).get("namespace"))]

    @property
    def scope(self) -> list[str]:
        return sorted(self.namespaces) if self.namespaces is not None else self.snap.namespaces

    def namespace_regex(self) -> str:
        """For `namespace=~"…"` in PromQL/LogQL."""
        return "|".join(self.scope) if self.namespaces is not None else ".+"

    @property
    def minutes(self) -> int:
        return max(1, int((self.end - self.start).total_seconds() // 60) + 1)

    def time(self, text: str | None) -> datetime:
        """A Kubernetes timestamp; the end of the window when there is none."""
        return parse_time(text) or self.end

    def in_window(self, at: datetime | None) -> bool:
        return at is not None and self.start <= at <= self.end

    def since(self, events: Sequence[KEvent]) -> datetime:
        """When these events started, but not before the window."""
        return max(min(e.since for e in events), self.start)

    def kevents_for(self, kind: str, ns: str | None, name: str, *reasons: str) -> list[KEvent]:
        return [e for e in self.kevents if (e.kind, e.name) == (kind, name)
                and e.namespace in (ns, None) and (not reasons or e.reason in reasons)]


class Found:
    """The events found so far, one per (type, entity)."""

    def __init__(self) -> None:
        self.events: dict[str, Event] = {}

    def add(self, type_: str, entity: Entity, at: datetime, summary: str, *evidence: Quote,
            severity: Severity | None = None, end: datetime | None = None, **attrs: Any) -> Event:
        """`end`: when the state was last seen, for one that is over; None = still on.
        `severity`: only where the type alone doesn't settle it."""
        if type_ not in EVENT_TYPES:
            raise ValueError(f"Unknown event type {type_!r}")
        if severity is None:
            change = EVENT_TYPES[type_].category == "change"
            severity = "critical" if type_ in _CRITICAL else "info" if change else "warning"
        event_id = f"{type_}:{entity.key}"
        ev = self.events.get(event_id)
        if ev is None:
            ev = Event(event_id, type_, entity, at, summary, severity, end=end, attrs=attrs)
            self.events[event_id] = ev
        else:  # the same fact from another source: earliest start, evidence from both
            ev.start = min(ev.start, at)
            ev.end = None if ev.end is None or end is None else max(ev.end, end)
            ev.attrs.update({k: v for k, v in attrs.items() if v is not None})
        for source, text, when in evidence:
            n = len(ev.evidence)
            if text and n < MAX_EVIDENCE_PER_EVENT and text not in {e.text for e in ev.evidence}:
                ev.evidence.append(Evidence(f"{event_id}#{n + 1}", source, text, when))
        return ev

    def all(self) -> list[Event]:
        return sorted(self.events.values(), key=lambda e: e.start)


def condition(obj: dict[str, Any], type_: str) -> dict[str, Any]:
    """One entry of status.conditions, {} when absent."""
    return next((c for c in status_of(obj).get("conditions") or [] if c.get("type") == type_), {})


def from_unix(ts: float) -> datetime:
    return datetime.fromtimestamp(float(ts), tz=UTC)


def hhmm(at: datetime | None) -> str:
    """For a quote. It names the zone: the page shows the reader's own time beside it."""
    return at.strftime("%H:%M:%S UTC") if at else "?"


def kevent_evidence(events: Sequence[KEvent]) -> list[Quote]:
    """The two most recent events as quotes: 'BackOff ×12: Back-off restarting…'."""
    return [(e.source, f"{e.reason}{f' ×{e.count}' if e.count > 1 else ''}: {e.message}", e.at)
            for e in sorted(events, key=lambda e: e.at, reverse=True)[:2]]


def series_values(series: dict[str, Any]) -> Points:
    """[(unix_ts, value)] of one Prometheus/Loki matrix series, NaN/Inf dropped."""
    pairs = ((float(ts), float(v)) for ts, v in series.get("values") or [])
    return [(ts, v) for ts, v in pairs if math.isfinite(v)]


def fill_steps(points: Points, start: float, end: float, step: int) -> Points:
    """Every step from `start` to `end`, 0 where the series has no sample (Loki returns none for
    a step with nothing to count), so a step up from silence can be found."""
    if not points:
        return []
    have = {round(t, 3): v for t, v in points}
    t = points[0][0] - ((points[0][0] - start) // step) * step
    out = []
    while t <= end + 1e-6:
        out.append((t, have.get(round(t, 3), 0.0)))
        t += step
    return out


def last_onset(points: Points, threshold: float, gap: int = 4) -> int | None:
    """Where the latest stretch at or above `threshold` began (dips of up to `gap` samples
    don't end a stretch)."""
    start = None
    for i in range(len(points) - 1, -1, -1):
        if points[i][1] >= threshold:
            if start is not None and start - i > gap:
                break
            start = i
    return start


def ended_at(points: Points, threshold: float) -> datetime | None:
    """When a series last stood at or above `threshold`; None when it still does."""
    above = [t for t, v in points if v >= threshold]
    return from_unix(above[-1]) if above and above[-1] != points[-1][0] else None


def spike(points: Points, *, min_ratio: float = 3.0, min_absolute: float = 0.0) -> Step | None:
    """First point after the baseline (the window's first 30%) that is clearly above it."""
    if len(points) < 6:
        return None
    cut = max(3, int(len(points) * 0.3))
    med, mad = _median_mad([v for _, v in points[:cut]])
    threshold = max(med + 4 * mad, med * min_ratio, min_absolute)
    return next(((i, med, v) for i, (_, v) in enumerate(points) if i >= cut and v > threshold),
                None)


def step_up(points: Points, **kw: float) -> Step | None:
    """A sustained step up (change point), else a short burst (spike)."""
    return change_point(points, **kw) or spike(points, **kw)


def _median_mad(values: Sequence[float]) -> tuple[float, float]:
    """The median, and the median absolute deviation from it."""
    med = median(values)
    return med, median(abs(v - med) for v in values)


def change_point(points: Points, *, min_ratio: float = 3.0, min_absolute: float = 0.0,
                 min_segment: int = 3, min_score: float = 4.0) -> Step | None:
    """Where the series steps UP, wherever that is in the window.

    Tries every split into before | after:

        score = (median after − median before) / (1.4826 · MAD before)

    There is a step when the best score reaches `min_score` and the new level is high enough. It is
    at the split whose two sides stay closest to their own median: many splits share the best
    score's medians, so the score alone put the step minutes early.
    """
    values = [v for _, v in points]
    best: tuple[float, float, float] | None = None  # (score, median before, median after)
    fits = []
    for k in range(min_segment, len(values) - min_segment + 1):
        before, after = values[:k], values[k:]
        low, mad = _median_mad(before)
        high = median(after)
        # A flat baseline has MAD 0: use a small fraction of its level instead.
        score = (high - low) / (1.4826 * mad or max(abs(low) * 0.05, 1e-9))
        if best is None or score > best[0]:
            best = (score, low, high)
        if high > low:
            misfit = sum(abs(v - low) for v in before) + sum(abs(v - high) for v in after)
            fits.append((misfit, k, low, high))
    if best is None or best[0] < min_score or best[2] < max(min_absolute, best[1] * min_ratio):
        return None
    return min(fits)[1:]  # not empty: the best split itself steps up


def linear_trend(points: Points) -> tuple[float, float]:
    """Least-squares (slope per second, r²) of the series."""
    xs, ys = [t for t, _ in points], [v for _, v in points]
    if len(points) < 3 or len(set(xs)) == 1:
        return 0.0, 0.0
    slope = linear_regression(xs, ys).slope
    if len(set(ys)) == 1:
        return slope, 0.0
    return slope, correlation(xs, ys) ** 2
