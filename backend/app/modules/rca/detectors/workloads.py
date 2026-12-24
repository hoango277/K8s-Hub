"""Controller-level symptoms: replicas missing, rollouts stuck, services with no ready backend,
volume claims pending, autoscalers capped."""
# fmt: off

from __future__ import annotations

from app.modules.rca.detectors import Context, Found, condition, hhmm, kevent_evidence
from app.modules.rca.model import Entity
from app.modules.rca.snapshot import meta, ns_of, parse_time, spec_of, status_of
from app.modules.rca.topology import workload

_ENDPOINTS_CHANGED = "endpoints.kubernetes.io/last-change-trigger-time"
# (snapshot list, kind, the status field that counts its good pods, the word for "good")
_CONTROLLERS = (("deployments", "Deployment", "availableReplicas", "available"),
                ("statefulsets", "StatefulSet", "readyReplicas", "ready"),
                ("daemonsets", "DaemonSet", "numberReady", "ready"))


def _replicas(ctx: Context, found: Found) -> None:
    for attr, kind, field, word in _CONTROLLERS:
        for obj in ctx.objects(attr):
            name, status = meta(obj)["name"], status_of(obj)
            w = workload(ns_of(obj), name, kind)
            rollout = condition(obj, "Progressing")
            if rollout.get("reason") == "ProgressDeadlineExceeded":
                at = ctx.time(rollout.get("lastTransitionTime"))
                found.add("RolloutStuck", w, at,
                          f"Rollout of {name} exceeded its progress deadline",
                          ("k8s", "Progressing=False ProgressDeadlineExceeded: "
                           f"{rollout.get('message', '')}", at))
            want = int((status.get("desiredNumberScheduled") if kind == "DaemonSet"
                        else spec_of(obj).get("replicas", 1)) or 0)
            good = int(status.get(field) or 0)
            if good >= want:
                continue
            # Only Deployments have this condition, so only they say since when.
            missing = condition(obj, "Available")
            since = parse_time(missing.get("lastTransitionTime")
                               if missing.get("status") == "False" else None)
            text = f"{kind} {name}: desired {want}, {word} {good}"
            if kind == "Deployment":
                text += f", updated {status.get('updatedReplicas', 0)}"
            found.add("ReplicasUnavailable", w, since or ctx.end,
                      f"{name}: {good}/{want} replicas {word}", ("k8s", text, since),
                      severity="warning" if good else "critical", desired=want, available=good)


def _services(ctx: Context, found: Found) -> None:
    endpoints = {(ns_of(e), meta(e)["name"]): e for e in ctx.snap.endpoints}
    for svc in ctx.objects("services"):
        ns, name = ns_of(svc), meta(svc)["name"]
        ep = endpoints.get((ns, name), {})
        subsets = ep.get("subsets") or []
        # No selector: ExternalName, or endpoints managed by hand.
        if not spec_of(svc).get("selector") or any(s.get("addresses") for s in subsets):
            continue
        not_ready = sum(len(s.get("notReadyAddresses") or []) for s in subsets)
        changed = parse_time((meta(ep).get("annotations") or {}).get(_ENDPOINTS_CHANGED))
        entity = Entity("Service", ns, name)
        # A Service that never had a backend and nobody calls is idle by design (`pg-ro` on lab1).
        if not (not_ready or ctx.in_window(changed) or ctx.topo.related(entity, "backend_workloads")
                or ctx.topo.related(entity, "service_callers")):
            continue
        at = changed or ctx.end
        found.add("ServiceNoEndpoints", entity, at,
                  f"Service {name} has no ready endpoints ({not_ready} not ready)",
                  ("k8s", f"Endpoints {name}: 0 ready, {not_ready} not ready, last change "
                   f"{hhmm(at)}", at), not_ready=not_ready)


def _pvcs(ctx: Context, found: Found) -> None:
    for pvc in ctx.objects("pvcs"):
        if status_of(pvc).get("phase") != "Pending":
            continue
        ns, name, sc = ns_of(pvc), meta(pvc)["name"], spec_of(pvc).get("storageClassName")
        at = ctx.time(meta(pvc).get("creationTimestamp"))
        found.add("PvcPending", Entity("PVC", ns, name), at,
                  f"Volume claim {name} is pending (storage class {sc or 'default'})",
                  ("k8s", f"PVC {name}: Pending since {hhmm(at)}, storageClassName={sc}", at),
                  *kevent_evidence(ctx.kevents_for("PersistentVolumeClaim", ns, name)),
                  storage_class=sc)


def _hpas(ctx: Context, found: Found) -> None:
    for hpa in ctx.objects("hpas"):
        name, top = meta(hpa)["name"], spec_of(hpa).get("maxReplicas")
        current, limited = status_of(hpa).get("currentReplicas"), condition(hpa, "ScalingLimited")
        if current is None or top is None or int(current) < int(top):
            continue
        at = ctx.time(limited.get("lastTransitionTime"))
        found.add("HpaAtMax", Entity("HPA", ns_of(hpa), name), at,
                  f"Autoscaler {name} is at its maximum ({top} replicas)",
                  ("k8s", f"HPA {name}: current {current} = max {top}; "
                   f"{limited.get('message', '')}", at))


async def detect(ctx: Context, found: Found) -> None:
    for find in (_replicas, _services, _pvcs, _hpas):
        find(ctx, found)
