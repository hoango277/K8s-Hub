"""Fixes for the top root-cause candidates — computed here from the events, never invented by the
LLM: it may only PICK one by id (report.py). A cause with no safe fix gets ADVICE, a sentence.

Proposing goes through the normal approval flow and is NEVER auto-executed: a person reads the diff.
"""
# fmt: off
# ruff: noqa: E501  (_ADVICE is a table: one sentence per line)

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from app.modules.nl_command import planner
from app.modules.nl_command.planner import ActionPlan

if TYPE_CHECKING:
    from app.db.models.approval import Approval
    from app.db.models.rca import RcaHypothesis, RcaRun

_WORKLOAD_KINDS = ("Deployment", "StatefulSet", "DaemonSet")


@dataclass
class Fix:
    id: str
    event_id: str
    action: Literal["set_image", "scale", "advice"]
    title: str
    params: dict[str, Any] = field(default_factory=dict)

    @property
    def proposable(self) -> bool:
        return self.action != "advice"

    def to_json(self) -> dict[str, Any]:
        return {**asdict(self), "proposable": self.proposable}


# One sentence for a cause with no concrete fix. The {names} are filled in by _advice.
_MEMORY = "Raise the memory limit of container {container} in {name}, or find what uses the memory (peak {peak} of the limit)."
_NODE = "Node {name}: free capacity (lower requests of idle workloads, remove unused ones) or add a node."
_REQUESTS = "{name} became {what} with no Kubernetes event behind it: check its network path and the dependencies it calls (traces), then its own logs."
_ADVICE = {
    "Rollout": "Review what changed in the rollout of {name} ({changed}) and revert it, e.g. `kubectl rollout undo`.",
    "GitOpsSync": "Roll Argo CD application {application} back to {before} (History and rollback in Argo CD), or revert the commit — a manual change would be overwritten.",
    "HelmRelease": "Roll Helm release {release} back: `helm rollback {release} {older} -n {release_namespace}`.",
    "SecretChange": "Check the recent change to Secret {name} (rotated password, expired certificate) and restart the pods that read it once it is fixed.",
    "ConfigChange": "Review the recent edit of ConfigMap {name} and restore the previous values; pods read it at start-up.",
    "ServiceChange": "Review the recent edit of Service {name}{ports}, and restore the previous spec.",
    "MemoryLeak": "Container {container} in {name} keeps growing (~{growth_per_hour:.0%} of its limit per hour): profile it for a leak; a restart only buys time.",
    "MemoryNearLimit": _MEMORY,
    "OOMKilled": _MEMORY,
    "CpuThrottling": "Container {container} in {name} is CPU-throttled ({peak:.0%} of periods at the peak): raise its CPU limit or find what is using the CPU.",
    "NodeSaturated": _NODE,
    "NodePressure": _NODE,
    "NodeNotReady": _NODE,
    "PvcPending": "Volume claim {name} can't bind: check that storage class {storage} exists and can provision.",
    "ImagePullError": "Check the image name/tag {image} and the registry credentials (imagePullSecrets).",
    "ContainerConfigError": "Create the missing ConfigMap/Secret or key the container references.",
    "LatencySpike": _REQUESTS,
    "ErrorRateSpike": _REQUESTS,
}


def _advice(etype: str, name: str, ns: str, attrs: dict[str, Any]) -> str | None:
    if etype not in _ADVICE:
        return None
    a = {"container": "?", "release": "?", "application": "?", "release_namespace": ns,
         "growth_per_hour": 0, "peak": 0 if etype == "CpuThrottling" else "near", **attrs}
    revision, bad = a.get("revision") or "?", a.get("unexposed_target_ports") or []
    return _ADVICE[etype].format(**{
        **a, "name": name, "image": a.get("image") or "",
        "changed": ", ".join(a.get("env_changed") or []) or "pod template",
        "before": "its previous revision" if revision == "?" else f"the revision before {revision}",
        "older": max((a.get("version") or 0) - 1, 1),
        "ports": f": targetPort {', '.join(map(str, bad))} is not a port of its pods" if bad
        else " (ports, targetPort, selector)",
        "storage": a.get("storage_class") or "(default)",
        "what": "slower" if etype == "LatencySpike" else "failing more"})


def _fixes_for(ev: dict[str, Any]) -> list[Fix]:
    """Fix candidates for ONE event (its JSON form, as stored in rca_runs.graph)."""
    etype, ent, attrs, eid = ev["type"], ev["entity"], ev.get("attrs") or {}, ev["id"]
    ns, name, kind = ent.get("namespace"), ent.get("name"), ent.get("sub")
    if kind in _WORKLOAD_KINDS:
        target = {"kind": kind.lower(), "namespace": ns, "name": name}
        if etype == "Rollout" and attrs.get("images"):
            return [Fix(f"rollback:{eid}:{container}", eid, "set_image",
                        f"Roll back {name} container {container} to {old} (from {new})",
                        {**target, "container": container, "image": old})
                    for container, (old, new) in attrs["images"].items() if old]
        previous = attrs.get("previous")
        if (etype in ("ScaleChange", "ApprovalExecuted") and attrs.get("action", "scale") == "scale"
                and (attrs.get("replicas") == 0 or previous)):
            n = int(previous or 1)
            return [Fix(f"scale:{eid}", eid, "scale",
                        f"Scale {name} back to {n} replica{'s' if n != 1 else ''}",
                        {**target, "replicas": n})]
    advice = _advice(etype, name, ns, attrs)
    return [Fix(f"advice:{eid}", eid, "advice", advice)] if advice else []


def candidates(graph: dict[str, Any], chains: list[list[str]]) -> list[Fix]:
    """Fixes for the ranked root causes, in rank order. `chains`: each hypothesis's chain.

    When the root has no concrete fix, the next events of its chain are tried: an approved
    "scale to 0" has no replica count, but the ScaleChange it caused does.
    """
    events = {e["id"]: e for e in graph.get("events") or []}
    out: dict[str, Fix] = {}
    for chain in chains:
        found: list[Fix] = []
        for eid in chain[:3]:
            fixes = _fixes_for(events[eid]) if eid in events else []
            found += [f for f in fixes if f.id not in out]
            if any(f.proposable for f in found):
                break
        out |= {f.id: f for f in found}
    return list(out.values())


def for_run(run: RcaRun, hyps: list[RcaHypothesis]) -> list[Fix]:
    """`candidates` of a stored diagnosis."""
    return candidates(run.graph or {}, [h.chain or [h.event_id] for h in hyps])


def auto_pick(report: dict[str, Any], chains: dict[int, list[str]],
              fixes: dict[str, Fix]) -> tuple[Fix | None, str]:
    """The fix to propose without a click after the AI report, or why there is none: only a
    concrete fix, from the chain of the cause the AI named the root AND confirmed.

    `fixes`: the candidates recomputed from the stored graph — the report's copy is not trusted.
    """
    picked = (report.get("fix") or {}).get("id")
    fix, root = fixes.get(picked), report.get("root_cause_rank")
    verdicts = {v.get("rank"): v.get("status") for v in report.get("verdicts") or []}
    problems = (
        (not picked, "The AI didn't pick a fix."),
        (fix is None, "The AI's fix is not a candidate of this diagnosis."),
        (fix and not fix.proposable, "The AI's pick is advice, not a change."),
        (root is None, "The AI didn't name a root cause."),
        (verdicts.get(root) != "confirmed", f"The AI didn't confirm cause #{root}."),
        (fix and fix.event_id not in chains.get(root, [])[:3],
         f"The AI's fix doesn't belong to cause #{root}."))
    reason = next((text for bad, text in problems if bad), "")
    return (None if reason else fix), reason


async def build_plan(fix: Fix) -> ActionPlan:
    """The approval plan for a fix (raises ToolInputError when it no longer applies)."""
    if not fix.proposable:
        raise ValueError("This suggestion is advice only; there is no change to propose.")
    p = fix.params
    target = (p["kind"], p["namespace"], p["name"])
    if fix.action == "set_image":
        return await planner.plan_set_image(*target, p["container"], p["image"])
    return await planner.plan_scale(*target, p["replicas"])


async def propose(fix: Fix, *, requested_by: uuid.UUID | None, email: str, request_text: str,
                  risk_flags: list[dict[str, Any]] | None = None) -> Approval:
    """Dry-run the fix and store it as a pending approval. Never executes it, whoever asked.

    The role is the caller's own when they are the requester (namespace grants depend on it),
    "user" otherwise (the AI report). Raises ToolInputError or ApprovalError.
    """
    from app.core.permissions import current_actor
    from app.services import approval_service as approvals  # it imports the executor stack

    plan, current = await build_plan(fix), current_actor()
    role = current.role if current is not None and current.id == requested_by else "user"
    actor = approvals.Actor(id=requested_by, email=email, role=role)
    return await approvals.propose(plan, actor=actor, source="rca", request_text=request_text,
                                   risk_flags=risk_flags, allow_auto_execute=False)
