"""Who calls whom, from metrics: Beyla's CLIENT-side metrics in Prometheus."""
# fmt: off

from __future__ import annotations

from datetime import datetime

from app.integrations.prometheus import client as prom
from app.modules.rca.topology import Topology, workload

_OWNERS = {"k8s_deployment_name": "Deployment", "k8s_statefulset_name": "StatefulSet",
           "k8s_daemonset_name": "DaemonSet"}
METRICS = ("http_client_request_duration_seconds_count",
           "db_client_operation_duration_seconds_count")


def add_metric_dependencies(topo: Topology, rows: list[dict]) -> int:
    """One "caller → service" edge per row; returns how many are new."""
    added = 0
    for m in (row.get("metric") or {} for row in rows):
        ns, address = m.get("k8s_namespace_name"), m.get("server_address")
        caller = next((workload(ns, m[label], _OWNERS[label]) for label in _OWNERS
                       if m.get(label)), None)
        if ns and address and caller and caller.key in topo.entities:
            service = topo.resolve_host(address, ns, by_prefix=True)
            added += bool(service and topo.add_dependency(caller, service, "metric"))
    return added


async def discover(topo: Topology, end: datetime, minutes: int) -> str | None:
    """Add the calls seen in the window; returns a warning, or None."""
    from app.modules.tools.guard import allowed_namespaces

    allowed = allowed_namespaces()
    where = f'{{k8s_namespace_name=~"{"|".join(allowed)}"}}' if allowed else ""
    by = ", ".join(["k8s_namespace_name", *_OWNERS, "server_address"])
    for metric in METRICS:
        query = f"sum by ({by}) (increase({metric}{where}[{minutes}m])) > 0"
        try:
            add_metric_dependencies(topo, await prom.query(query, at=end.timestamp()))
        except prom.PrometheusError as exc:
            return f"Service calls from metrics unavailable (Prometheus): {exc}"
    return None
