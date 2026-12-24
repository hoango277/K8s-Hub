"""The dependency graph between cluster objects — Groot's "service dependency graph"."""
# fmt: off

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from typing import Any

from app.modules.rca.model import Entity
from app.modules.rca.snapshot import Snapshot, meta, ns_of

_WORKLOAD_KINDS = ("Deployment", "StatefulSet", "DaemonSet")

# The forms a host name takes inside a configuration value or a log line: in a URL, host:port,
# dotted, and a bare name after a label ("Host: user-service", `"addr": "db"`, "connect to x").
_HOST_FORMS = [re.compile(rx, re.I) for rx in (
    r"[a-z][a-z0-9+.-]*://(?:[^@/\s]*@)?([a-z0-9][a-z0-9.-]*)",
    r"(?<![\w.-])([a-z0-9][a-z0-9.-]*[a-z0-9]):\d{2,5}\b",
    r"(?<![\w.-])([a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)+)(?![\w-])",
    r"\b(?:(?:host(?:name)?|addr(?:ess)?|server|upstream|endpoint)\"?\s*[:=]\s*"
    r"|(?:connect(?:ing|ed)?\s+to|dial(?:ing)?(?:\s+tcp)?)\s+)\"?([a-z0-9][a-z0-9.-]*[a-z0-9])")]
_BARE = re.compile(r"[a-z0-9][a-z0-9.-]*[a-z0-9]", re.I)
# A bare value like `langfuse-redis` only counts as a host when the variable says so — otherwise
# DATABASE_NAME=langfuse would "call" a Service named langfuse.
_HOSTISH_VAR = re.compile(
    r"HOST|URL|URI|ADDR|ENDPOINT|SERVER|DSN|CONN|BROKER|UPSTREAM|BACKEND", re.I)
_TELEMETRY = re.compile(r"(?:^|-)(?:jaeger|zipkin|otel|opentelemetry|tempo|collector)(?:-|$)")

# Relations a rule may follow, from the EFFECT's entity to where a CAUSE may sit. "+" chains them:
# "owner+callee+pods" = pod → its workload → the workloads it calls → their pods.
RELATIONS = {
    "same", "any_node", "callee_services", "unmapped_peers",  # computed in Topology._step
    "owner", "pods", "node", "config", "volume",  # pod ↔ workload; pod → what it uses
    "backends", "backend_workloads", "backed_by",  # service → pods; service ↔ workloads
    "callee", "caller", "calls_service", "service_callers",  # who calls whom
    "hpa",  # workload → autoscaler
}


def workload(ns: str, name: str, sub: str = "") -> Entity:
    return Entity("Workload", ns, name, sub)


def candidate_hosts(value: str, var_name: str | None = None) -> set[str]:
    """Strings in `value` that may name a host. resolve_host() decides which are real."""
    found = {h for rx in _HOST_FORMS for h in rx.findall(value)}
    if var_name and _HOSTISH_VAR.search(var_name) and _BARE.fullmatch(value.strip()):
        found.add(value.strip())
    return {h.lower().rstrip(".") for h in found}


def _infrastructure(e: Entity) -> bool:
    """The cluster's own services (kube-system: DNS) and trace/telemetry collectors."""
    return e.namespace == "kube-system" or bool(_TELEMETRY.search(e.name))


class Topology:
    """The cluster's objects and the relations between them."""

    def __init__(self) -> None:
        self._edges: dict[tuple[str, str], set[Entity]] = defaultdict(set)
        self.entities: dict[str, Entity] = {}
        self.template_labels: dict[str, dict[str, str]] = {}  # workload key -> pod labels
        # (namespace, ReplicaSet) -> (workload kind, name): finds the owner of a deleted pod.
        self.rs_owner: dict[tuple[str, str], tuple[str, str]] = {}
        # (caller key, callee key) -> sources that saw the call (config, metric, trace…)
        self.dependencies: dict[tuple[str, str], set[str]] = defaultdict(set)

    # --- building -----------------------------------------------------------

    def add(self, entity: Entity) -> Entity:
        # Keep the first one registered (it carries the real workload kind in `sub`).
        return self.entities.setdefault(entity.key, entity)

    def link(self, src: Entity, relation: str, dst: Entity, inverse: str = "") -> None:
        """`inverse`: the relation's name read from `dst`, when something looks that way."""
        src, dst = self.add(src), self.add(dst)
        self._edges[src.key, relation].add(dst)
        if inverse:
            self._edges[dst.key, inverse].add(src)

    def resolve_host(self, host: str, from_ns: str | None, *,
                     by_prefix: bool = False) -> Entity | None:
        """The Service a host name points to, or None (external, unknown, a typo)."""
        labels = host.lower().rstrip(".").split(".")
        if "svc" in labels:
            i = labels.index("svc")
            labels = labels[i - 2:i] if i >= 2 else []
        elif len(labels) == 1 and from_ns:
            labels.append(from_ns)
        if len(labels) != 2:
            return None
        name, ns = labels
        exact = self.entities.get(f"Service/{ns}/{name}")
        if exact is not None or not by_prefix:
            return exact
        # Beyla reports `clickhouse` for Service `clickhouse-headless`: accept the ONE such match.
        matches = [e for k, e in self.entities.items() if k.startswith(f"Service/{ns}/{name}-")]
        return matches[0] if len(matches) == 1 else None

    def add_dependency(self, caller: Entity, target: Entity, source: str) -> bool:
        """`caller` (a workload) sends requests to `target` (a Service or workload)."""
        caller, target = self.add(caller), self.add(target)
        if caller.key == target.key:
            return False
        self.dependencies[caller.key, target.key].add(source)
        callees = {target}
        if target.kind == "Service":
            self.link(caller, "calls_service", target, "service_callers")
            callees = self._to(target, "backend_workloads")
        for callee in callees - {caller}:
            self.link(caller, "callee", callee, "caller")
        return True

    def ensure_pod(self, namespace: str, name: str) -> Entity:
        """The pod, linked to its owner even when it no longer exists."""
        if pod := self.entities.get(f"Pod/{namespace or '-'}/{name}"):
            return pod
        pod = self.add(Entity("Pod", namespace, name))
        # Its name tells: `<replicaset>-<5>` of a Deployment, `<name>-<x>` of the other two.
        base = name.rsplit("-", 1)[0]
        owner = self.rs_owner.get((namespace, base)) or next(
            ((w.sub, w.name) for w in self.workloads_in({namespace})
             if w.name == base and w.sub in ("StatefulSet", "DaemonSet")), None)
        if owner:
            self.link(pod, "owner", workload(namespace, owner[1], owner[0]), "pods")
        return pod

    # --- reading ------------------------------------------------------------

    def related(self, entity: Entity, relation: str) -> set[Entity]:
        """Entities reachable from `entity` over one relation or a chain (`owner+callee`)."""
        current = {self.entities.get(entity.key, entity)}
        for step in relation.split("+"):
            current = {e for c in current for e in self._step(c, step)}
        return current

    def _to(self, entity: Entity, *relations: str) -> set[Entity]:
        return {e for r in relations for e in self._edges.get((entity.key, r), ())}

    def _step(self, entity: Entity, relation: str) -> set[Entity]:
        if relation == "same":
            return {entity}
        if relation == "any_node":
            return {e for e in self.entities.values() if e.kind == "Node"}
        if relation == "callee_services":
            # Services it calls directly, and those in front of the workloads it calls.
            fronts = (self._to(w, "backed_by") for w in self._to(entity, "callee"))
            return self._to(entity, "calls_service").union(*fronts)
        if relation == "unmapped_peers":
            # Nothing seen of whom it calls (DNS and trace collectors say nothing about where its
            # requests go): every workload next to it is a possible dependency.
            if not all(map(_infrastructure, self._to(entity, "callee", "calls_service"))):
                return set()
            return {w for w in self.workloads_in({entity.namespace}) if w.key != entity.key}
        return self._to(entity, relation)

    def pod_owner(self, pod: Entity) -> Entity | None:
        return next(iter(self._to(pod, "owner")), None)

    def workloads_in(self, namespaces: set[str | None]) -> list[Entity]:
        workloads = (self.entities[k] for k in self.template_labels)
        return [w for w in workloads if w.namespace in namespaces]

    def dependency_namespaces(self, namespaces: set[str], depth: int = 2) -> set[str]:
        """Namespaces reachable from workloads in `namespaces` over "calls" edges."""
        seen, frontier = set(namespaces), set(self.workloads_in(namespaces))
        visited = set(frontier)
        for _ in range(depth):
            called = {e for w in frontier for e in self._to(w, "callee", "calls_service")}
            seen |= {e.namespace for e in called if e.namespace}
            frontier = {e for e in called if e.kind == "Workload"} - visited
            visited |= frontier
        return seen

    def dependencies_json(self) -> list[dict[str, Any]]:
        return [{"caller": caller, "callee": callee, "sources": sorted(sources)}
                for (caller, callee), sources in sorted(self.dependencies.items())]


# --- building from a snapshot --------------------------------------------------------


def _owner_of(obj: dict[str, Any], rs_owner: dict[tuple[str, str], tuple[str, str]]):
    """(workload kind, name) that owns a pod or ReplicaSet, or None."""
    for ref in meta(obj).get("ownerReferences") or []:
        kind, name = ref.get("kind"), ref.get("name")
        if kind == "ReplicaSet":
            return rs_owner.get((ns_of(obj), name))
        if kind in _WORKLOAD_KINDS:
            return kind, name
    return None


def _ref(obj: dict[str, Any], key: str, field: str = "name") -> str | None:
    return (obj.get(key) or {}).get(field)


def _pod_spec(obj: dict[str, Any]) -> tuple[list, list, list]:
    """(volumes, envFrom, env) over every container of a pod or pod template."""
    spec = obj.get("spec") or {}
    containers = [*(spec.get("containers") or []), *(spec.get("initContainers") or [])]
    return (spec.get("volumes") or [], [s for c in containers for s in c.get("envFrom") or []],
            [e for c in containers for e in c.get("env") or []])


def _references(pod: dict[str, Any]) -> Iterator[tuple[str, str | None]]:
    """(kind, name) of every ConfigMap and Secret a pod mounts or reads into env."""
    volumes, env_from, env = _pod_spec(pod)
    for v in volumes:
        yield "ConfigMap", _ref(v, "configMap")
        yield "Secret", _ref(v, "secret", "secretName")
    for s in env_from:
        yield from (("ConfigMap", _ref(s, "configMapRef")), ("Secret", _ref(s, "secretRef")))
    for v in (e.get("valueFrom") or {} for e in env):
        yield from (("ConfigMap", _ref(v, "configMapKeyRef")), ("Secret", _ref(v, "secretKeyRef")))


def _config_dependencies(topo: Topology, w: Entity, template: dict, configmaps: dict) -> None:
    """Hosts named in the workload's env and in the ConfigMaps it reads (never Secrets)."""
    ns = w.namespace or ""
    volumes, env_from, env = _pod_spec(template)
    values: list[tuple[str | None, Any]] = [(e.get("name"), e.get("value")) for e in env]
    for e in env:
        ref = (e.get("valueFrom") or {}).get("configMapKeyRef") or {}
        data = configmaps.get((ns, ref.get("name")), {})
        values.append((e.get("name"), data.get(ref.get("key"))))
    for s in env_from:
        values += configmaps.get((ns, _ref(s, "configMapRef")), {}).items()
    for v in volumes:  # mounted files: no variable names
        values += [(None, x) for x in configmaps.get((ns, _ref(v, "configMap")), {}).values()]
    for var, value in values:
        for host in candidate_hosts(value[:4000], var) if isinstance(value, str) else ():
            if svc := topo.resolve_host(host, ns):
                topo.add_dependency(w, svc, "config")


def build(snap: Snapshot) -> Topology:
    topo = Topology()
    templates: list[tuple[Entity, dict[str, Any]]] = []
    for kind, objects in zip(_WORKLOAD_KINDS, (snap.deployments, snap.statefulsets,
                                               snap.daemonsets), strict=True):
        for obj in objects:
            w = topo.add(workload(ns_of(obj), meta(obj)["name"], kind))
            template = (obj.get("spec") or {}).get("template") or {}
            topo.template_labels[w.key] = dict(meta(template).get("labels") or {})
            templates.append((w, template))
    for rs in snap.replicasets:
        if owner := _owner_of(rs, {}):
            topo.rs_owner[ns_of(rs), meta(rs)["name"]] = owner
    for node in snap.nodes:
        topo.add(Entity("Node", None, meta(node)["name"]))

    pods: dict[str, list[tuple[Entity, dict[str, str]]]] = defaultdict(list)  # by namespace
    for pod in snap.pods:
        ns, spec = ns_of(pod), pod.get("spec") or {}
        p = topo.add(Entity("Pod", ns, meta(pod)["name"]))
        pods[ns].append((p, meta(pod).get("labels") or {}))
        if owner := _owner_of(pod, topo.rs_owner):
            topo.link(p, "owner", workload(ns, owner[1], owner[0]), "pods")
        if spec.get("nodeName"):
            topo.link(p, "node", Entity("Node", None, spec["nodeName"]))
        for vol in spec.get("volumes") or []:
            if claim := vol.get("persistentVolumeClaim"):
                topo.link(p, "volume", Entity("PVC", ns, claim.get("claimName")))
        for kind, name in _references(pod):
            if name:
                topo.link(p, "config", Entity(kind, ns, name))

    for svc in snap.services:
        ns, selector = ns_of(svc), (svc.get("spec") or {}).get("selector") or {}
        s = topo.add(Entity("Service", ns, meta(svc)["name"]))
        behind = [(w, topo.template_labels[w.key]) for w in topo.workloads_in({ns})]
        for found, relation, inverse in ((pods[ns], "backends", ""),
                                         (behind, "backend_workloads", "backed_by")):
            for e, labels in found if selector else ():
                if selector.items() <= labels.items():
                    topo.link(s, relation, e, inverse)
    for hpa in snap.hpas:
        ns, ref = ns_of(hpa), (hpa.get("spec") or {}).get("scaleTargetRef") or {}
        if ref.get("kind") in _WORKLOAD_KINDS:
            topo.link(workload(ns, ref["name"], ref["kind"]), "hpa",
                      Entity("HPA", ns, meta(hpa)["name"]))

    # Dependencies last: they need Services and their backends to resolve.
    configmaps = {(ns_of(cm), meta(cm)["name"]): cm.get("data") or {} for cm in snap.configmaps}
    for w, template in templates:
        _config_dependencies(topo, w, template, configmaps)
    return topo
