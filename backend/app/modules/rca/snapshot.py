"""One read of everything an RCA run needs from the Kubernetes API — for the whole cluster, so a
diagnosis can follow a dependency into another namespace.

K8S_ALLOWED_NAMESPACES still applies. A kind that can't be listed is left empty with a warning.
Secret values are never read: pods reveal the names they reference, Secrets only their metadata.
"""
# fmt: off

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.core.config import get_settings
from app.integrations.k8s import resources as res
from app.integrations.k8s.client import K8sError
from app.modules.tools.guard import ToolInputError, allowed_namespaces, check_cluster_access

Objects = list[dict[str, Any]]

# kind name as resources.resolve_kind accepts it -> attribute on Snapshot
_KINDS = {**{k: f"{k}s" for k in ("pod", "replicaset", "deployment", "statefulset", "daemonset",
                                  "controllerrevision", "service", "configmap", "event")},
          "endpoints": "endpoints", "persistentvolumeclaim": "pvcs",
          "horizontalpodautoscaler": "hpas", "node": "nodes"}
# The API returns the first page only; events and ReplicaSets add up fast.
_LIMITS = {"event": 3000, "pod": 2000, "replicaset": 3000, "configmap": 2000, "node": 500,
           "applications.argoproj.io": 500}


def parse_time(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        return None


def meta(obj: dict[str, Any]) -> dict[str, Any]:
    return obj.get("metadata") or {}


def ns_of(obj: dict[str, Any]) -> str:
    return meta(obj).get("namespace") or ""


def spec_of(obj: dict[str, Any]) -> dict[str, Any]:
    return obj.get("spec") or {}


def status_of(obj: dict[str, Any]) -> dict[str, Any]:
    return obj.get("status") or {}


@dataclass
class Snapshot:
    taken_at: datetime
    pods: Objects = field(default_factory=list)
    replicasets: Objects = field(default_factory=list)
    deployments: Objects = field(default_factory=list)
    statefulsets: Objects = field(default_factory=list)
    daemonsets: Objects = field(default_factory=list)
    controllerrevisions: Objects = field(default_factory=list)
    services: Objects = field(default_factory=list)
    endpoints: Objects = field(default_factory=list)
    pvcs: Objects = field(default_factory=list)
    configmaps: Objects = field(default_factory=list)
    hpas: Objects = field(default_factory=list)
    events: Objects = field(default_factory=list)
    nodes: Objects = field(default_factory=list)
    secret_metadata: Objects = field(default_factory=list)  # change times, Helm's release records
    argocd_apps: Objects = field(default_factory=list)  # empty when Argo CD isn't installed
    warnings: list[str] = field(default_factory=list)

    @property
    def namespaces(self) -> list[str]:
        """Namespaces that have workloads, pods or services in the snapshot."""
        kinds = (self.pods, self.deployments, self.statefulsets, self.daemonsets, self.services)
        return sorted({ns_of(o) for objects in kinds for o in objects} - {""})


async def _everywhere(fetch: Callable[[str | None], Awaitable[Objects]]) -> Objects:
    """One cluster-wide list, or one per allowed namespace when the deployment is restricted."""
    lists = await asyncio.gather(*(fetch(ns) for ns in allowed_namespaces() or [None]))
    return [o for items in lists for o in items]


async def _list(name: str) -> tuple[Objects, str | None]:
    try:
        if name == "secret":
            if get_settings().SECURITY_HARDENED:
                return [], ("Secret reads are disabled by security policy; rotation history is "
                            "unavailable.")
            return await _everywhere(res.list_secret_metadata), None
        kind, limit = await res.resolve_kind(name), _LIMITS.get(name, 1000)
        if name == "node":
            check_cluster_access()
            return await res.list_objects(kind, None, limit=limit), None
        return await _everywhere(lambda ns: res.list_objects(kind, ns, limit=limit)), None
    except (K8sError, ToolInputError) as exc:
        return [], str(exc)


async def take() -> Snapshot:
    snap = Snapshot(taken_at=datetime.now(UTC))
    # No Argo CD on this cluster, or not visible: nothing to report.
    (snap.secret_metadata, error), (snap.argocd_apps, _) = await asyncio.gather(
        _list("secret"), _list("applications.argoproj.io"))
    if error:
        snap.warnings.append(f"Secret and Helm change history unknown: {error}")
    failed: dict[str, list[str]] = {}  # one line per distinct error, not per kind
    for name, (items, error) in zip(_KINDS, await asyncio.gather(*map(_list, _KINDS)), strict=True):
        setattr(snap, _KINDS[name], items)
        if error:
            failed.setdefault(error, []).append(name)
    snap.warnings += [f"Could not list {', '.join(n)}: {error}" for error, n in failed.items()]
    return snap
