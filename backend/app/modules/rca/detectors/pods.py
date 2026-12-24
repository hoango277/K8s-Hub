"""Pod and container states: what is broken now (pod status), and what broke earlier in the window
(Kubernetes events — the only trace of pods that were replaced since)."""
# fmt: off

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime
from typing import Any

from app.modules.rca.detectors import Context, Found, condition, hhmm, kevent_evidence
from app.modules.rca.snapshot import meta, parse_time, spec_of, status_of

_IMAGE_PULL = {"ImagePullBackOff", "ErrImagePull", "InvalidImageName", "ErrImageNeverPull"}
_CONFIG = {"CreateContainerConfigError", "CreateContainerError", "RunContainerError"}
_REASON_TYPES = {"Unhealthy": "ProbeFailed", "FailedScheduling": "Unschedulable",
                 "Evicted": "Evicted", "FailedMount": "VolumeMountFailed",
                 "FailedAttachVolume": "VolumeMountFailed", "OOMKilling": "OOMKilled"}
# For pod events whose reason alone is too vague ("Failed", "BackOff" cover several problems).
_MESSAGE_RULES = (
    ({"BackOff", "Failed"}, r"pull|ErrImage|image", "ImagePullError"),
    ({"Failed"}, r"CreateContainerConfigError|couldn't find key|not found|configmap|secret",
     "ContainerConfigError"),
    ({"BackOff"}, r"restarting failed container", "CrashLoop"),
)


def _from_status(ctx: Context, found: Found, obj: dict[str, Any]) -> None:
    status, phase = status_of(obj), status_of(obj).get("phase")
    pod = ctx.topo.ensure_pod(meta(obj).get("namespace") or "", meta(obj).get("name", "?"))
    began = parse_time(status.get("startTime"))
    images = {c.get("name"): c.get("image") for c in spec_of(obj).get("containers") or []}

    def add(type_: str, at: datetime | None, summary: str, text: str,
            seen: datetime | None = None, **attrs: Any) -> None:
        found.add(type_, pod, at or ctx.end, summary, ("k8s", text, seen), **attrs)

    def first_event(*reasons: str) -> datetime | None:
        events = ctx.kevents_for("Pod", pod.namespace, pod.name, *reasons)
        return ctx.since(events) if events else None

    for cs in [*(status.get("initContainerStatuses") or []),
               *(status.get("containerStatuses") or [])]:
        name, state, restarts = cs.get("name", "?"), cs.get("state") or {}, cs.get("restartCount")
        restarts = int(restarts or 0)
        waiting = state.get("waiting") or {}
        reason = waiting.get("reason")
        waits = f"{name}: {reason}: {(waiting.get('message') or '').strip()}"
        # How the previous run of this container ended.
        last = (cs.get("lastState") or {}).get("terminated") or {}
        died, exit_code = parse_time(last.get("finishedAt")), last.get("exitCode")
        why, code = last.get("reason", "?"), last.get("exitCode", "?")

        if why == "OOMKilled" and (ctx.in_window(died) or reason == "CrashLoopBackOff"):
            code = last.get("exitCode", 137)
            add("OOMKilled", died, f"Container {name} was OOM-killed (exit {code})",
                f"{name}: last terminated OOMKilled, exit code {code} at {hhmm(died)}", died,
                container=name)

        if reason in _IMAGE_PULL:
            image = images.get(name)
            add("ImagePullError", first_event("Failed", "BackOff") or began,
                f"Container {name} can't pull image {image or '?'}", waits,
                container=name, image=image)
        elif reason in _CONFIG:
            add("ContainerConfigError", first_event("Failed") or began,
                f"Container {name} can't start: {reason}", waits, container=name)
        elif reason == "CrashLoopBackOff":
            ended = f"last exit {why} (code {last.get('exitCode', '?')}) at {hhmm(died)}" \
                if last else "no termination recorded"
            add("CrashLoop", first_event("BackOff") or died,
                f"Container {name} is crash-looping ({restarts} restarts)",
                f"{name}: CrashLoopBackOff, {restarts} restarts, {ended}", died, container=name,
                restarts=restarts, exit_code=exit_code, exit_reason=last.get("reason"))
        elif restarts and ctx.in_window(died) and why != "OOMKilled":
            add("RestartSpike", died, f"Container {name} restarted (exit {why}, code {code})",
                f"{name}: {restarts} restarts, last at {hhmm(died)} ({why}, exit {code})", died,
                container=name, restarts=restarts, exit_code=exit_code)

        if phase == "Running" and state.get("running") and not cs.get("ready"):
            at = ctx.time(condition(obj, "Ready").get("lastTransitionTime"))
            add("PodNotReady", at, f"Container {name} is running but not ready",
                f"{name}: running, ready=false since {hhmm(at)}", at, container=name)

    if status.get("reason") == "Evicted":
        add("Evicted", began, "Pod was evicted", f"Evicted: {status.get('message', '')}")
    placed = condition(obj, "PodScheduled")
    if phase == "Pending" and placed.get("status") == "False":
        at, msg = ctx.time(placed.get("lastTransitionTime")), placed.get("message", "")
        add("Unschedulable", at, "Pod can't be scheduled on any node",
            f"{placed.get('reason', 'Unschedulable')}: {msg}", at, message=msg)


def _event_type(reason: str, message: str) -> str | None:
    if reason == "Unhealthy" and not re.search("probe", message, re.I):
        return None
    return _REASON_TYPES.get(reason) or next(
        (t for reasons, rx, t in _MESSAGE_RULES
         if reason in reasons and re.search(rx, message, re.I)), None)


def _from_events(ctx: Context, found: Found) -> None:
    groups = defaultdict(list)
    for e in ctx.kevents:
        if e.kind == "Pod" and e.type == "Warning" and ctx.in_scope(e.namespace):
            groups[e.namespace or "", e.name, _event_type(e.reason, e.message)].append(e)

    for (ns, name, type_), events in groups.items():
        if type_ is None:
            continue
        message, total = events[-1].message, sum(e.count for e in events)
        attrs: dict[str, Any] = {}
        summary = f"{events[-1].reason} on pod {name} ({total}×)"
        if type_ == "ProbeFailed":
            m = re.search(r"(Readiness|Liveness|Startup) probe", message, re.I)
            attrs["probe"] = m[1].lower() if m else None
            what = (attrs["probe"] or "health").capitalize()
            summary = f"{what} probe failing on pod {name} ({total}×)"
        elif type_ == "Unschedulable":
            attrs["message"], summary = message, f"Pod {name} can't be scheduled"
        found.add(type_, ctx.topo.ensure_pod(ns, name), ctx.since(events), summary,
                  *kevent_evidence(events), **attrs)


async def detect(ctx: Context, found: Found) -> None:
    for obj in ctx.objects("pods"):
        _from_status(ctx, found, obj)
    _from_events(ctx, found)
