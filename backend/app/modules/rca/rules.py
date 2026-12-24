"""Causal rules: which event can cause which, and where to look for it. No rule, no edge.

Read from the EFFECT's side: effect "CrashLoop on Pod p" —relation "owner"→ Workload w: look there
for a "Rollout" that started before the effect, within `max_lag`, when `when(cause, effect)` holds.
Weights are this project's own: 0.9 = "almost always the reason", 0.5 = "a plausible contributor".
"""
# fmt: off
# ruff: noqa: E501  (a table: one rule per line)

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

from app.modules.rca.model import EVENT_TYPES, Event
from app.modules.rca.topology import RELATIONS

# How long after a cause its effect may still appear.
FAST = timedelta(minutes=30)
SLOW = timedelta(hours=6)  # config edits bite when pods next restart
# A cause may be stamped slightly AFTER its effect: metric samples are taken every step, events are
# aggregated, and detectors time different things.
SLACK = timedelta(minutes=3)

Condition = Callable[[Event, Event], bool]


@dataclass(frozen=True)
class Rule:
    id: str
    cause: str
    effect: str
    relation: str
    weight: float
    why: str
    max_lag: timedelta = FAST
    when: Condition | None = None


# --- conditions -------------------------------------------------------------------


def _cause(test: Callable[[dict], object]) -> Condition:
    return lambda cause, _effect: bool(test(cause.attrs))


def _effect(test: Callable[[dict], object]) -> Condition:
    return lambda _cause, effect: bool(test(effect.attrs))


def _message_has(*words: str) -> Callable[[dict], bool]:
    return lambda a: any(w in str(a.get("message", "")) for w in words)


_image_changed = _cause(lambda a: a.get("image_changed"))
_resources_changed = _cause(lambda a: a.get("resources_changed"))
_config_or_env_changed = _cause(lambda a: a.get("env_changed") or a.get("volumes_changed")
                                or a.get("command_changed"))
_scaled_to_zero = _cause(lambda a: a.get("replicas") == 0)
_scaled_up = _cause(lambda a: (a.get("replicas") or 0) > (a.get("previous") or 0))
_readiness = _cause(lambda a: a.get("probe") in (None, "readiness"))
_scale_action = _cause(lambda a: a.get("action") == "scale")
_image_action = _cause(lambda a: a.get("action") in ("set_image", "apply"))
# 137 = SIGKILL: what the kernel OOM killer sends.
_killed = _effect(lambda a: a.get("exit_code") == 137 or a.get("exit_reason") == "OOMKilled")
_not_enough_resources = _effect(_message_has("Insufficient", "Too many pods"))
_unbound_claim = _effect(
    lambda a: not a.get("message", "") or _message_has("PersistentVolumeClaim", "unbound")(a)
)


def _began_with_it(cause: Event, effect: Event) -> bool:
    """Throttling that began minutes before the effect is not why the effect began."""
    return effect.start - cause.start <= SLACK


def _slow_enough(cause: Event, effect: Event) -> bool:
    """A caller waits at most as long as its callee slowed down: a callee 0.06 s slower can't
    explain a caller 2.4 s slower. Without the levels there is nothing to compare: allowed."""
    return cause.rise is None or effect.rise is None or cause.rise >= 0.5 * effect.rise


# --- the rules ----------------------------------------------------------------------

_POD_FAILURES = ("CrashLoop", "ImagePullError", "ContainerConfigError", "Unschedulable",
                 "PodNotReady", "Evicted", "OOMKilled", "VolumeMountFailed")

RULES: list[Rule] = [
    # --- changes made by someone → what they break -----------------------------
    Rule("rollout-image-pull", "Rollout", "ImagePullError", "owner", 0.95, "The rollout changed the image, and the new image can't be pulled", when=_image_changed),
    Rule("rollout-crash", "Rollout", "CrashLoop", "owner", 0.85, "Pods of the new rollout crash on start"),
    Rule("rollout-config-error", "Rollout", "ContainerConfigError", "owner", 0.9, "The rollout changed env/volumes the container can't resolve", when=_config_or_env_changed),
    Rule("rollout-probe", "Rollout", "ProbeFailed", "owner", 0.7, "Pods of the new rollout fail their health probe"),
    Rule("rollout-oom", "Rollout", "OOMKilled", "owner", 0.75, "The rollout changed resource limits", when=_resources_changed),
    Rule("rollout-unschedulable", "Rollout", "Unschedulable", "owner", 0.85, "The rollout raised resource requests beyond what the nodes can fit", when=_resources_changed),
    Rule("rollout-memory", "Rollout", "MemoryNearLimit", "owner", 0.6, "Memory use rose after the rollout"),
    Rule("rollout-logs", "Rollout", "LogErrorSpike", "owner", 0.6, "New errors in the logs right after the rollout"),
    Rule("rollout-errors", "Rollout", "ErrorRateSpike", "same", 0.75, "Request errors rose right after the rollout"),
    Rule("rollout-latency", "Rollout", "LatencySpike", "same", 0.6, "Latency rose right after the rollout"),
    Rule("rollout-stuck", "Rollout", "RolloutStuck", "same", 0.8, "This rollout is the one that can't finish"),
    Rule("config-crash", "ConfigChange", "CrashLoop", "config", 0.8, "The pod reads a ConfigMap that was just edited", max_lag=SLOW),
    Rule("config-config-error", "ConfigChange", "ContainerConfigError", "config", 0.9, "The pod references a key/ConfigMap that was just changed", max_lag=SLOW),
    Rule("config-probe", "ConfigChange", "ProbeFailed", "config", 0.6, "The pod reads a ConfigMap that was just edited", max_lag=SLOW),
    Rule("config-logs", "ConfigChange", "LogErrorSpike", "config", 0.6, "Errors began after a ConfigMap the pod reads was edited", max_lag=SLOW),
    Rule("config-mount", "ConfigChange", "VolumeMountFailed", "config", 0.7, "A ConfigMap the pod mounts was changed", max_lag=SLOW),
    Rule("scale-zero-endpoints", "ScaleChange", "ServiceNoEndpoints", "backend_workloads", 0.95, "The workload behind this Service was scaled to 0", when=_scaled_to_zero),
    Rule("scale-up-unschedulable", "ScaleChange", "Unschedulable", "owner", 0.6, "Scaling up added pods the cluster has no room for", when=_scaled_up),
    Rule("approval-scale", "ApprovalExecuted", "ScaleChange", "same", 0.95, "This scale was applied through K8s-Hub", when=_scale_action),
    Rule("approval-rollout", "ApprovalExecuted", "Rollout", "same", 0.95, "This rollout was applied through K8s-Hub", when=_image_action),
    Rule("approval-endpoints", "ApprovalExecuted", "ServiceNoEndpoints", "backend_workloads", 0.8, "A change applied through K8s-Hub to the workload behind this Service"),
    Rule("cordon-unschedulable", "NodeCordon", "Unschedulable", "any_node", 0.5, "A node was cordoned, leaving less room to schedule", when=_not_enough_resources),
    # --- resources → pod states ---------------------------------------------------
    Rule("memory-oom", "MemoryNearLimit", "OOMKilled", "same", 0.95, "Memory reached the limit, then the container was killed"),
    Rule("memory-crash", "MemoryNearLimit", "CrashLoop", "same", 0.85, "Memory reaches the limit and the container is killed (exit 137)", when=_killed),
    Rule("memory-restart", "MemoryNearLimit", "RestartSpike", "same", 0.85, "Memory reached the limit and the container was killed (exit 137)", when=_killed),
    Rule("throttle-latency", "CpuThrottling", "LatencySpike", "pods", 0.6, "Pods of this workload are CPU-throttled", when=_began_with_it),
    Rule("throttle-probe", "CpuThrottling", "ProbeFailed", "same", 0.5, "A throttled container answers its probe too slowly", when=_began_with_it),
    Rule("node-pressure-evicted", "NodePressure", "Evicted", "node", 0.9, "The node was under pressure and evicted the pod"),
    Rule("node-notready-pod", "NodeNotReady", "PodNotReady", "node", 0.9, "The pod's node is not ready"),
    Rule("node-notready-crash", "NodeNotReady", "RestartSpike", "node", 0.6, "Containers restarted when their node went down"),
    Rule("node-full-unschedulable", "NodeSaturated", "Unschedulable", "any_node", 0.85, "Nodes have no allocatable room left for the pod's requests", max_lag=SLOW, when=_not_enough_resources),
    Rule("pvc-unschedulable", "PvcPending", "Unschedulable", "volume", 0.9, "The pod waits for a volume claim that isn't bound", max_lag=SLOW, when=_unbound_claim),
    Rule("pvc-mount", "PvcPending", "VolumeMountFailed", "volume", 0.85, "The volume claim the pod mounts isn't bound", max_lag=SLOW),
    Rule("hpa-latency", "HpaAtMax", "LatencySpike", "hpa", 0.5, "The autoscaler can't add more replicas"),
    # --- within a pod -------------------------------------------------------------
    Rule("oom-crash", "OOMKilled", "CrashLoop", "same", 0.9, "The container keeps being OOM-killed"),
    Rule("logs-crash", "LogErrorSpike", "CrashLoop", "same", 0.5, "The container logs errors before crashing"),
    Rule("logs-restart", "LogErrorSpike", "RestartSpike", "same", 0.5, "The container logged errors before restarting"),
    Rule("probe-notready", "ProbeFailed", "PodNotReady", "same", 0.85, "The readiness probe fails, so the pod isn't ready", when=_readiness),
    Rule("probe-restart", "ProbeFailed", "RestartSpike", "same", 0.6, "A failing liveness probe restarts the container"),
    Rule("crash-notready", "CrashLoop", "PodNotReady", "same", 0.6, "A crash-looping container is never ready"),
    # --- pods → their workload / service ------------------------------------------
    *[
        Rule(f"{failure.lower()}-replicas", failure, "ReplicasUnavailable", "pods", 0.8,
             "Pods of this workload are failing, so replicas are missing")
        for failure in _POD_FAILURES
    ],
    *[
        Rule(f"{failure.lower()}-rollout-stuck", failure, "RolloutStuck", "pods", 0.75,
             "New pods of the rollout fail, so it can't finish")
        for failure in ("CrashLoop", "ImagePullError", "ContainerConfigError", "Unschedulable",
                        "ProbeFailed")
    ],
    *[
        Rule(f"{failure.lower()}-endpoints", failure, "ServiceNoEndpoints", "backends", 0.8,
             "The Service's pods are not ready, so it has no endpoints")
        for failure in ("ProbeFailed", "PodNotReady", "CrashLoop", "Evicted")
    ],
    # --- across services (calls) --------------------------------------------------
    Rule("endpoints-caller-errors", "ServiceNoEndpoints", "ErrorRateSpike", "callee_services", 0.85, "This workload calls a Service that has no ready endpoints"),
    Rule("downstream-caller-errors", "DownstreamErrors", "ErrorRateSpike", "callee", 0.85, "Calls from this workload to a dependency fail"),
    Rule("downstream-caller-latency", "DownstreamErrors", "LatencySpike", "callee", 0.6, "Calls from this workload to a dependency fail or retry"),
    Rule("replicas-downstream", "ReplicasUnavailable", "DownstreamErrors", "same", 0.8, "The called workload is missing replicas"),
    Rule("crash-downstream", "CrashLoop", "DownstreamErrors", "pods", 0.8, "Pods of the called workload are crash-looping"),
    Rule("logs-downstream", "LogErrorSpike", "DownstreamErrors", "pods", 0.6, "The called workload logs new errors"),
    Rule("errors-downstream", "ErrorRateSpike", "DownstreamErrors", "same", 0.7, "The called workload itself returns errors"),
    Rule("replicas-caller-errors", "ReplicasUnavailable", "ErrorRateSpike", "callee", 0.7, "A workload this one calls is missing replicas"),
    # --- more changes and resources (cải tiến 07/10/2026) ----------------------------
    Rule("gitops-rollout", "GitOpsSync", "Rollout", "same", 0.95, "This rollout came from an Argo CD sync"),
    Rule("gitops-config", "GitOpsSync", "ConfigChange", "same", 0.95, "This ConfigMap was changed by an Argo CD sync"),
    Rule("helm-rollout", "HelmRelease", "Rollout", "same", 0.95, "This rollout came from a Helm upgrade"),
    Rule("helm-config", "HelmRelease", "ConfigChange", "same", 0.95, "This ConfigMap was changed by a Helm upgrade"),
    *[
        Rule(f"secret-{effect.lower()}", "SecretChange", effect, "config", weight,
             "The pod reads a Secret that was just changed", max_lag=SLOW)
        for effect, weight in (("CrashLoop", 0.8), ("ContainerConfigError", 0.9),
                               ("ProbeFailed", 0.6), ("LogErrorSpike", 0.6))
    ],
    Rule("leak-near-limit", "MemoryLeak", "MemoryNearLimit", "same", 0.9, "Memory kept growing until it reached the limit", max_lag=SLOW),
    Rule("leak-oom", "MemoryLeak", "OOMKilled", "same", 0.9, "Memory kept growing until the container was killed", max_lag=SLOW),
    Rule("leak-crash", "MemoryLeak", "CrashLoop", "same", 0.8, "Memory keeps growing and the container is killed (exit 137)", max_lag=SLOW, when=_killed),
    Rule("leak-restart", "MemoryLeak", "RestartSpike", "same", 0.8, "Memory kept growing and the container was killed (exit 137)", max_lag=SLOW, when=_killed),
    Rule("rollout-leak", "Rollout", "MemoryLeak", "owner", 0.6, "Memory started growing after the rollout", max_lag=SLOW),
    # --- slowness and errors that travel along calls (Chaos Mesh evaluation, 10/12/2026) -------
    # A dependency that is slow or failing makes the workloads calling it slow or failing too.
    Rule("slow-callee-latency", "LatencySpike", "LatencySpike", "callee", 0.7, "A service this workload calls became slower", when=_slow_enough),
    Rule("throttle-callee-latency", "CpuThrottling", "LatencySpike", "callee+pods", 0.6, "Pods of a service this workload calls are CPU-throttled", when=_began_with_it),
    Rule("errors-callee-errors", "ErrorRateSpike", "ErrorRateSpike", "callee", 0.7, "A service this workload calls returns errors"),
    # DownstreamErrors(X) = calls TO X failed, X's errors as its callers see them: what makes X
    # return errors makes them fail (Chaos Mesh s10: front-end -> orders failed, so load-generator
    # -> front-end failed, and the two stood apart).
    Rule("errors-callee-downstream", "ErrorRateSpike", "DownstreamErrors", "callee", 0.7, "A service this workload calls returns errors"),
    Rule("downstream-callee-downstream", "DownstreamErrors", "DownstreamErrors", "callee", 0.7, "Calls to a service this workload calls fail"),
    # --- calls unknown: the change next door (AIOpsLab evaluation, 11/12/2026) ----------------
    # The calls rules need to know whom a workload calls.
    *[
        Rule(f"{change.lower()}-unmapped-{effect.lower()}", change, effect, relation + tail, 0.4,
             "A workload next to this one changed just before, and whom this one calls is unknown",
             max_lag=timedelta(minutes=10))
        for change, tail in (("Rollout", ""), ("ScaleChange", ""), ("ServiceChange", "+backed_by"))
        for effect, relation in (("LogErrorSpike", "owner+unmapped_peers"),
                                 ("ErrorRateSpike", "unmapped_peers"),
                                 ("LatencySpike", "unmapped_peers"))
    ],
    # --- an edited Service (AIOpsLab evaluation, 11/12/2026) ----------------------------------
    # A Service whose targetPort or selector moved sends its callers to nothing: connections are
    # refused or it has no endpoints.
    Rule("service-edit-endpoints", "ServiceChange", "ServiceNoEndpoints", "same", 0.9, "The Service's selector or ports were edited"),
    Rule("service-edit-caller-errors", "ServiceChange", "ErrorRateSpike", "callee_services", 0.85, "A Service this workload calls was edited"),
    Rule("service-edit-caller-latency", "ServiceChange", "LatencySpike", "callee_services", 0.6, "A Service this workload calls was edited"),
    Rule("service-edit-caller-logs", "ServiceChange", "LogErrorSpike", "owner+callee_services", 0.7, "A Service this pod's workload calls was edited"),
    Rule("service-edit-downstream", "ServiceChange", "DownstreamErrors", "backed_by", 0.8, "The Service in front of the called workload was edited"),
]

# --- failures that travel along dependencies ----------------------------------------
# A caller fails when something it depends on is down: its pods crash on start ("can't connect to
# the database"), log errors, fail readiness, or its requests fail.
_CALLEE_DOWN = (
    ("ReplicasUnavailable", "callee", 0.75), ("ServiceNoEndpoints", "callee_services", 0.8),
    ("CrashLoop", "callee+pods", 0.7), ("PodNotReady", "callee+pods", 0.65),
    ("RestartSpike", "callee+pods", 0.55), ("OOMKilled", "callee+pods", 0.6))
_BROKEN = [  # what a failing callee breaks: the pods of its caller, and the caller's own requests
    *((e, "owner+", "this pod depends on") for e in ("CrashLoop", "RestartSpike", "LogErrorSpike", "ProbeFailed")),
    *((e, "", "this workload calls") for e in ("ErrorRateSpike", "LatencySpike", "DownstreamErrors"))]
_WRITTEN = {(r.cause, r.effect, r.relation) for r in RULES}
RULES += [
    Rule(f"dep-{cause.lower()}-{effect.lower()}", cause, effect, via + relation, weight, f"A service {whose} is failing ({cause})")
    for cause, relation, weight in _CALLEE_DOWN
    for effect, via, whose in _BROKEN if (cause, effect, via + relation) not in _WRITTEN]

_BY_EFFECT: dict[str, list[Rule]] = defaultdict(list)
for r in RULES:  # fail at import on a typo rather than silently never matching
    if not {r.cause, r.effect} <= EVENT_TYPES.keys() or not RELATIONS.issuperset(r.relation.split("+")) or not 0 < r.weight <= 1:
        raise ValueError(f"RCA rule {r.id}: unknown event type or relation, or a bad weight")
    _BY_EFFECT[r.effect].append(r)
if len({r.id for r in RULES}) != len(RULES):
    raise ValueError("RCA rules: duplicate id")


def rules_for(effect_type: str) -> list[Rule]:
    return _BY_EFFECT.get(effect_type, [])
