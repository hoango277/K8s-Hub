"""RCA phase 1: event history parsing, topology, and the cluster-state detectors.

Everything here runs on hand-written Kubernetes objects — no cluster, no
Prometheus. The detectors that query telemetry (metrics/logs/traces) are
covered through their pure helpers (spike, new_templates).
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

from app.integrations.loki.client import LogLine
from app.modules.rca import events_store, topology
from app.modules.rca.detectors import Context, Found, changes, pods, spike, workloads
from app.modules.rca.detectors.logs import new_templates
from app.modules.rca.snapshot import Snapshot
from app.modules.tools.redact import redact_object

NS = "shop"
T0 = datetime(2026, 10, 7, 10, 0, tzinfo=UTC)


_NAMESPACED_ATTRS = (
    "pods",
    "replicasets",
    "deployments",
    "statefulsets",
    "daemonsets",
    "controllerrevisions",
    "services",
    "endpoints",
    "ingresses",
    "pvcs",
    "configmaps",
    "hpas",
)


def namespaced(snap: Snapshot, ns: str = NS) -> Snapshot:
    """Fixtures are written without metadata.namespace: put them all in `ns`."""
    for attr in _NAMESPACED_ATTRS:
        for obj in getattr(snap, attr):
            obj.setdefault("metadata", {}).setdefault("namespace", ns)
    return snap


def iso(minutes: float) -> str:
    return (T0 + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def rs(name: str, deploy: str, revision: int, created: float, image: str, env=None) -> dict:
    return {
        "metadata": {
            "name": name,
            "creationTimestamp": iso(created),
            "annotations": {changes.REVISION: str(revision)},
            "ownerReferences": [{"kind": "Deployment", "name": deploy}],
        },
        "spec": {
            "template": {
                "metadata": {"labels": {"app": deploy}},
                "spec": {"containers": [{"name": "app", "image": image, "env": env or []}]},
            }
        },
    }


def deployment(name: str, replicas: int = 1, available: int = 1) -> dict:
    return {
        "metadata": {"name": name},
        "spec": {"replicas": replicas, "template": {"metadata": {"labels": {"app": name}}}},
        "status": {"availableReplicas": available},
    }


def pod(name: str, rs_name: str, app: str, **status) -> dict:
    return {
        "metadata": {
            "name": name,
            "labels": {"app": app},
            "ownerReferences": [{"kind": "ReplicaSet", "name": rs_name}],
        },
        "spec": {"nodeName": "lab1", "containers": [{"name": "app", "image": "api:2"}]},
        "status": {"phase": "Running", **status},
    }


def api_event(kind: str, name: str, reason: str, message: str, first: float, last=None, n=1):
    return {
        "type": "Warning" if reason not in ("ScalingReplicaSet",) else "Normal",
        "reason": reason,
        "message": message,
        "involvedObject": {"kind": kind, "name": name, "namespace": NS},
        "firstTimestamp": iso(first),
        "lastTimestamp": iso(first if last is None else last),
        "count": n,
    }


def run(snap: Snapshot, *detectors, start=-60.0, end=30.0, approvals=None) -> Found:
    topo = topology.build(namespaced(snap))
    kevents = [e for e in (events_store.from_api(o) for o in snap.events) if e]
    ctx = Context(
        snap,
        topo,
        kevents,
        T0 + timedelta(minutes=start),
        T0 + timedelta(minutes=end),
        approvals=approvals or [],
    )
    found = Found()
    for d in detectors:
        asyncio.run(d.detect(ctx, found))
    return found


# --- events_store -----------------------------------------------------------------


def test_api_event_keeps_first_and_last_occurrence():
    ev = events_store.from_api(api_event("Pod", "p", "BackOff", "Back-off", 1, last=9, n=40))
    assert ev and ev.count == 40
    assert ev.since == T0 + timedelta(minutes=1)
    assert ev.at == T0 + timedelta(minutes=9)


def test_loki_event_line_json_and_logfmt():
    ts = int((T0.timestamp()) * 1e9)
    as_json = LogLine(
        ts,
        {"namespace": NS},
        json.dumps(
            {
                "reason": "Unhealthy",
                "kind": "Pod",
                "name": "p",
                "type": "Warning",
                "msg": "Readiness probe failed",
            }
        ),
    )
    as_logfmt = LogLine(ts, {"namespace": NS}, 'kind=Pod name=p reason=Killing type=Normal msg="x"')
    garbage = LogLine(ts, {}, "not an event")
    a, b = events_store.from_loki(as_json), events_store.from_loki(as_logfmt)
    assert a and a.reason == "Unhealthy" and a.message == "Readiness probe failed"
    assert a.namespace == NS and a.at == T0 and a.source == "loki"
    assert b and b.reason == "Killing" and b.kind == "Pod"
    assert events_store.from_loki(garbage) is None


# --- topology -----------------------------------------------------------------------


def test_topology_links_pods_services_config_and_deleted_pods():
    snap = Snapshot(T0)
    snap.deployments = [deployment("api")]
    snap.replicasets = [rs("api-7d9f", "api", 2, -10, "api:2")]
    p = pod("api-7d9f-abcde", "api-7d9f", "api")
    p["spec"]["containers"][0]["envFrom"] = [{"configMapRef": {"name": "api-config"}}]
    snap.pods = [p]
    snap.services = [{"metadata": {"name": "api"}, "spec": {"selector": {"app": "api"}}}]
    topo = topology.build(namespaced(snap))

    pod_e = topo.entities[f"Pod/{NS}/api-7d9f-abcde"]
    assert {e.name for e in topo.related(pod_e, "owner")} == {"api"}
    assert {e.name for e in topo.related(pod_e, "config")} == {"api-config"}
    assert {e.kind for e in topo.related(pod_e, "node")} == {"Node"}
    svc = topo.entities[f"Service/{NS}/api"]
    assert {e.name for e in topo.related(svc, "backend_workloads")} == {"api"}

    # A pod seen only in event history still finds its Deployment by name.
    gone = topo.ensure_pod(NS, "api-7d9f-zzzzz")
    assert topo.pod_owner(gone) and topo.pod_owner(gone).name == "api"


def test_view_draws_workloads_with_their_pods_services_and_calls():
    """The diagnosis page's service map: web calls api; api's pod crash-loops and the
    ConfigMap it reads was edited."""
    snap = Snapshot(T0)
    web = deployment("web")
    web["metadata"]["annotations"] = {topology.DEPENDS_ON_ANNOTATION: "api"}
    snap.deployments = [web, deployment("api"), deployment("idle")]
    snap.replicasets = [rs("api-7d9f", "api", 2, -10, "api:2")]
    p = pod("api-7d9f-abcde", "api-7d9f", "api")
    p["spec"]["containers"][0]["envFrom"] = [{"configMapRef": {"name": "api-config"}}]
    snap.pods = [p]
    snap.services = [{"metadata": {"name": "api"}, "spec": {"selector": {"app": "api"}}}]
    topo = topology.build(namespaced(snap))
    events = {f"Pod/{NS}/api-7d9f-abcde", f"ConfigMap/{NS}/api-config"}

    # Read back as the pipeline stores it: through redact_object, which must
    # leave the ids alone (a field named "key" would come back "[REDACTED]").
    view = redact_object(topo.view({NS}, events))
    nodes = {n["id"]: n for n in view["nodes"]}
    assert len(nodes) == len(view["nodes"])
    assert nodes[f"Pod/{NS}/api-7d9f-abcde"]["parent"] == f"Workload/{NS}/api"
    assert nodes[f"Service/{NS}/api"]["parent"] == f"Workload/{NS}/api"
    assert "parent" not in nodes[f"ConfigMap/{NS}/api-config"]
    edges = {(e["source"], e["target"], e["kind"]): e["sources"] for e in view["edges"]}
    assert edges[(f"Workload/{NS}/web", f"Workload/{NS}/api", "calls")] == ["annotation"]
    assert (f"Workload/{NS}/api", f"ConfigMap/{NS}/api-config", "uses") in edges
    # Cut to two cards: the ones with events come first, the idle workload goes.
    small = topo.view({NS}, events, limit=2)
    cards = {n["id"] for n in small["nodes"] if "parent" not in n}
    assert small["truncated"] and f"Workload/{NS}/idle" not in cards
    assert f"Workload/{NS}/api" in cards


def test_depends_on_annotation_adds_call_edges():
    snap = Snapshot(T0)
    web = deployment("web")
    web["metadata"]["annotations"] = {topology.DEPENDS_ON_ANNOTATION: "api, db"}
    snap.deployments = [web, deployment("api"), deployment("db")]
    topo = topology.build(namespaced(snap))
    callees = topo.related(topology.workload(NS, "web"), "callee")
    assert {e.name for e in callees} == {"api", "db"}


def test_a_mounted_service_config_names_the_services_it_calls():
    """SocialNetwork mounts service-config.json, {"user-service": {"addr": "user-service",
    "port": 9090}, ...}, into its services: whom they call is written there."""
    snap = Snapshot(T0)
    front = deployment("nginx-thrift")
    front["spec"]["template"]["spec"] = {
        "volumes": [{"name": "cfg", "configMap": {"name": "service-config"}}],
        "containers": [{"name": "app"}],
    }
    snap.deployments = [front, deployment("user-service")]
    snap.services = [{"metadata": {"name": "user-service"},
                      "spec": {"selector": {"app": "user-service"}}}]  # fmt: skip
    config = ('{"user-service": {"addr": "user-service", "port": 9090}, '
              '"jaeger": {"host": "localhost"}}')  # fmt: skip
    snap.configmaps = [
        {"metadata": {"name": "service-config"}, "data": {"service-config.json": config}}
    ]
    topo = topology.build(namespaced(snap))
    called = topo.related(topology.workload(NS, "nginx-thrift"), "calls_service")
    assert {e.name for e in called} == {"user-service"}


def test_connection_refused_is_an_error_line():
    import re

    from app.modules.tools.builtin.logs import ERROR_PATTERN

    line = "TSocket::open() connect() <Host: user-service Port: 9090>: Connection refused"
    assert re.search(ERROR_PATTERN, line)


# --- pods ---------------------------------------------------------------------------


def test_crashloop_with_oom_last_state():
    snap = Snapshot(T0)
    snap.pods = [
        pod(
            "api-1-a",
            "api-1",
            "api",
            containerStatuses=[
                {
                    "name": "app",
                    "ready": False,
                    "restartCount": 7,
                    "state": {"waiting": {"reason": "CrashLoopBackOff"}},
                    "lastState": {
                        "terminated": {"reason": "OOMKilled", "exitCode": 137, "finishedAt": iso(5)}
                    },
                }
            ],
        )
    ]
    snap.events = [
        api_event("Pod", "api-1-a", "BackOff", "Back-off restarting failed container", 2, 20, 30)
    ]
    found = run(snap, pods)
    crash = found.events[f"CrashLoop:Pod/{NS}/api-1-a"]
    assert crash.start == T0 + timedelta(minutes=2)  # first BackOff, not the last one
    assert crash.attrs["exit_code"] == 137
    oom = found.events[f"OOMKilled:Pod/{NS}/api-1-a"]
    assert oom.start == T0 + timedelta(minutes=5)
    assert all(len(e.text) <= 300 for e in crash.evidence)


def test_image_pull_and_unschedulable():
    snap = Snapshot(T0)
    bad = pod(
        "api-2-b",
        "api-2",
        "api",
        containerStatuses=[
            {
                "name": "app",
                "state": {"waiting": {"reason": "ImagePullBackOff", "message": "not found"}},
            }
        ],
    )
    pending = pod("api-2-c", "api-2", "api")
    pending["status"] = {
        "phase": "Pending",
        "conditions": [
            {
                "type": "PodScheduled",
                "status": "False",
                "reason": "Unschedulable",
                "message": "0/1 nodes are available: 1 Insufficient cpu.",
                "lastTransitionTime": iso(3),
            }
        ],
    }
    snap.pods = [bad, pending]
    found = run(snap, pods)
    assert found.events[f"ImagePullError:Pod/{NS}/api-2-b"].attrs["image"] == "api:2"
    unsched = found.events[f"Unschedulable:Pod/{NS}/api-2-c"]
    assert "Insufficient cpu" in unsched.attrs["message"]


def test_probe_failure_from_events_of_a_deleted_pod():
    snap = Snapshot(T0)
    snap.deployments = [deployment("api")]
    snap.replicasets = [rs("api-3", "api", 3, -30, "api:3")]
    snap.events = [
        api_event("Pod", "api-3-gone1", "Unhealthy", "Readiness probe failed: HTTP 500", 4, 9, 12)
    ]
    found = run(snap, pods)
    ev = found.events[f"ProbeFailed:Pod/{NS}/api-3-gone1"]
    assert ev.attrs["probe"] == "readiness"
    assert ev.start == T0 + timedelta(minutes=4)


# --- workloads ----------------------------------------------------------------------


def test_service_without_ready_endpoints_and_pending_pvc():
    snap = Snapshot(T0)
    snap.services = [{"metadata": {"name": "api"}, "spec": {"selector": {"app": "api"}}}]
    snap.endpoints = [
        {"metadata": {"name": "api"}, "subsets": [{"notReadyAddresses": [{"ip": "10.0.0.1"}]}]}
    ]
    snap.pvcs = [
        {
            "metadata": {"name": "data", "creationTimestamp": iso(1)},
            "spec": {"storageClassName": "nope"},
            "status": {"phase": "Pending"},
        }
    ]
    snap.events = [
        api_event(
            "PersistentVolumeClaim",
            "data",
            "ProvisioningFailed",
            'storageclass "nope" not found',
            1,
        )
    ]
    found = run(snap, workloads)
    assert found.events[f"ServiceNoEndpoints:Service/{NS}/api"].attrs["not_ready"] == 1
    pvc = found.events[f"PvcPending:PVC/{NS}/data"]
    assert pvc.attrs["storage_class"] == "nope"
    assert any("not found" in e.text for e in pvc.evidence)


def test_deployment_missing_replicas():
    snap = Snapshot(T0)
    snap.deployments = [deployment("api", replicas=3, available=0)]
    found = run(snap, workloads)
    ev = found.events[f"ReplicasUnavailable:Workload/{NS}/api"]
    assert ev.severity == "critical" and ev.attrs["desired"] == 3


# --- changes ------------------------------------------------------------------------


def test_rollout_diff_names_changed_image_and_env_without_values():
    snap = Snapshot(T0)
    snap.deployments = [deployment("api")]
    snap.replicasets = [
        rs("api-1", "api", 1, -500, "api:1", env=[{"name": "DB_URL", "value": "secret-ish"}]),
        rs("api-2", "api", 2, -5, "api:2", env=[{"name": "DB_URL", "value": "changed"}]),
    ]
    found = run(snap, changes)
    ev = found.events[f"Rollout:Workload/{NS}/api"]
    assert ev.attrs["image_changed"] is True
    assert ev.attrs["images"] == {"app": ["api:1", "api:2"]}
    assert ev.attrs["env_changed"] == ["app.DB_URL"]
    assert ev.attrs["previous_images"] == {"app": "api:1"}
    assert not any("changed" in e.text.split("DB_URL")[-1] for e in ev.evidence)
    assert "secret-ish" not in json.dumps(ev.to_json())


def test_scale_of_newest_replicaset_is_a_change_but_rollout_scaling_is_not():
    snap = Snapshot(T0)
    snap.deployments = [deployment("api")]
    snap.replicasets = [rs("api-1", "api", 1, -500, "api:1"), rs("api-2", "api", 2, -40, "api:2")]
    snap.events = [
        # The rollout itself: new RS up, old RS down — not scale changes.
        api_event(
            "Deployment", "api", "ScalingReplicaSet", "Scaled up replica set api-2 from 0 to 1", -40
        ),
        api_event(
            "Deployment",
            "api",
            "ScalingReplicaSet",
            "Scaled down replica set api-1 from 1 to 0",
            -39,
        ),
        # Someone scales to zero later.
        api_event(
            "Deployment", "api", "ScalingReplicaSet", "Scaled down replica set api-2 from 1 to 0", 2
        ),
    ]
    found = run(snap, changes)
    scale = found.events[f"ScaleChange:Workload/{NS}/api"]
    assert scale.attrs["replicas"] == 0 and scale.start == T0 + timedelta(minutes=2)
    assert f"Rollout:Workload/{NS}/api" in found.events


def test_configmap_edit_and_executed_approval():
    snap = Snapshot(T0)
    snap.configmaps = [
        {
            "metadata": {
                "name": "api-config",
                "creationTimestamp": iso(-1000),
                "managedFields": [{"time": iso(-1000)}, {"time": iso(-3)}],
            },
            "data": {"LOG_LEVEL": "x"},
        },
        {"metadata": {"name": "old", "creationTimestamp": iso(-1000)}, "data": {}},
        # Edited too, but no pod reads it: it can't explain a symptom.
        {
            "metadata": {
                "name": "unused",
                "creationTimestamp": iso(-1000),
                "managedFields": [{"time": iso(-2)}],
            },
            "data": {},
        },
    ]
    app = pod("api-1-a", "api-1", "api")
    app["spec"]["containers"][0]["envFrom"] = [{"configMapRef": {"name": "api-config"}}]
    snap.pods = [app]
    approvals = [
        {
            "id": "a1",
            "kind": "scale",
            "title": "Scale Deployment api to 0",
            "namespace": NS,
            "target": "Deployment/api",
            "status": "executed",
            "executed_at": T0 + timedelta(minutes=1),
            "requested_by_email": "u@x",
            "decided_by_email": "admin@x",
        }
    ]
    found = run(snap, changes, approvals=approvals)
    cm = found.events[f"ConfigChange:ConfigMap/{NS}/api-config"]
    assert cm.attrs["how"] == "edited" and cm.start == T0 + timedelta(minutes=-3)
    assert f"ConfigChange:ConfigMap/{NS}/old" not in found.events
    assert f"ConfigChange:ConfigMap/{NS}/unused" not in found.events
    assert found.events[f"ApprovalExecuted:Workload/{NS}/api"].attrs["approval_id"] == "a1"


# --- telemetry helpers ----------------------------------------------------------------


def test_change_point_reports_when_the_level_changed():
    """Chaos Mesh s02 on lab1: carts p95 0.02 s -> 2.4 s at the 12th of 24 samples was
    reported at the 4th, where the medians already differed just as much."""
    from app.modules.rca.detectors import change_point

    step = [(float(i), 0.02) for i in range(11)] + [(float(i), 2.4) for i in range(11, 24)]
    assert change_point(step, min_ratio=2.0, min_absolute=0.05) == (11, 0.02, 2.4)
    noisy = [(float(i), 0.02 + 0.002 * (i % 3)) for i in range(14)]
    noisy += [(float(i), 2.4 + 0.1 * (i % 2)) for i in range(14, 24)]
    hit = change_point(noisy, min_ratio=2.0, min_absolute=0.05)
    assert hit is not None and hit[0] == 14


def test_ended_at_marks_a_state_that_is_over():
    from app.modules.rca.detectors import ended_at

    over = [(0.0, 0.1), (60.0, 0.9), (120.0, 0.8), (180.0, 0.1)]
    assert ended_at(over, 0.25) == datetime.fromtimestamp(120, UTC)
    assert ended_at(over[:3], 0.25) is None  # still above the line at the last sample
    assert ended_at([(0.0, 0.1)], 0.25) is None


def test_last_onset_times_the_stretch_going_on_now():
    """Chaos Mesh s01 (20261210-final4): the tail of the case before over the line at the first
    sample, a quiet gap, then the CPU stress; short dips don't split a stretch."""
    from app.modules.rca.detectors import last_onset

    two = [(float(i), 1.0) for i in range(3)] + [(float(i), 0.1) for i in range(3, 15)]
    two += [(float(i), 1.0) for i in range(15, 24)]
    assert last_onset(two, 0.25) == 15
    dips = [(float(i), 1.0 if i % 3 else 0.1) for i in range(24)]
    assert last_onset(dips, 0.25) == 1
    assert last_onset([(0.0, 0.1)], 0.25) is None


def test_spike_needs_a_clear_jump_over_baseline():
    flat = [(float(i), 2.0) for i in range(20)]
    assert spike(flat) is None
    jump = flat[:12] + [(12.0, 30.0)] + flat[13:]
    hit = spike(jump, min_absolute=5)
    assert hit and hit[0] == 12 and hit[1] == 2.0


def test_fill_steps_puts_zero_where_there_is_no_sample():
    from app.modules.rca.detectors import fill_steps

    filled = fill_steps([(60.0, 3.0), (90.0, 1.0)], start=0.0, end=105.0, step=15)
    assert filled == [(0.0, 0.0), (15.0, 0.0), (30.0, 0.0), (45.0, 0.0), (60.0, 3.0),
                      (75.0, 0.0), (90.0, 1.0), (105.0, 0.0)]  # fmt: skip
    assert fill_steps([], 0.0, 60.0, 15) == []


def test_error_lines_of_a_pod_quiet_before_are_a_step_up():
    """AIOpsLab wrong_bin_usage on lab1: frontend logged no error line, then about 100 every
    15 s once profile ran the wrong binary. Loki returns only the counts after the fault."""
    from app.modules.rca.detectors.logs import count_step, error_step_up

    step = count_step(6)
    assert step == 15
    after = [(float(t), 100.0) for t in range(240, 361, step)]
    points, hit = error_step_up(after, 0.0, 360.0, step)
    assert len(points) == 25 and points[0] == (0.0, 0.0)
    assert hit is not None and points[hit[0]][0] == 240.0
    stray = [(float(t), 1.0) for t in range(0, 361, 60)]  # one error line now and then
    assert error_step_up(stray, 0.0, 360.0, step)[1] is None


def test_a_tenfold_latency_step_under_200ms_is_a_latency_spike():
    """Sock Shop's carts under a Chaos Mesh CPU stress: p95 0.018 s -> 0.185 s. The old 200 ms
    floor missed it; a step that stays under 50 ms is still ignored."""
    from app.modules.rca.detectors.metrics import LATENCY_STEP, _step_up

    slow = [(float(i), 0.018) for i in range(20)] + [(float(20 + i), 0.185) for i in range(8)]
    hit = _step_up(slow, **LATENCY_STEP)
    assert hit is not None and hit[1] == 0.018 and hit[2] == 0.185
    tiny = [(float(i), 0.010) for i in range(20)] + [(float(20 + i), 0.030) for i in range(8)]
    assert _step_up(tiny, **LATENCY_STEP) is None


def test_new_templates_only_reports_errors_that_appeared_after_the_spike():
    old = [(float(i), f"ERROR cache miss for key {i}") for i in range(10)]
    new = [(100.0 + i, f"ERROR connection refused to db-{i}:5432") for i in range(5)]
    out = new_templates(old + new, since=100.0)
    assert len(out) == 1
    template, count = out[0]
    assert "connection refused" in template and count == 5


def test_edited_service_is_a_change_and_names_a_target_port_its_pods_lack():
    """AIOpsLab k8s_target_port on lab1: user-service's targetPort 9090 -> 9999; the pods
    declare 9090. A Service only created in the window is no edit."""
    snap = Snapshot(T0)
    snap.services = [
        {"metadata": {"name": "user-service", "creationTimestamp": iso(-30),
                      "managedFields": [{"time": iso(-30)}, {"time": iso(-2)}]},
         "spec": {"selector": {"app": "user-service"},
                  "ports": [{"port": 9090, "targetPort": 9999}]}},
        {"metadata": {"name": "fresh", "creationTimestamp": iso(-1),
                      "managedFields": [{"time": iso(-1)}]},
         "spec": {"selector": {"app": "fresh"}, "ports": [{"port": 80}]}},
    ]  # fmt: skip
    app = pod("user-service-1-a", "user-service-1", "user-service")
    app["spec"]["containers"][0]["ports"] = [{"containerPort": 9090}]
    snap.pods = [app]
    found = run(snap, changes)
    ev = found.events[f"ServiceChange:Service/{NS}/user-service"]
    assert ev.attrs["unexposed_target_ports"] == [9999]
    assert ev.severity == "warning" and "9999 is not a port of its pods" in ev.summary
    assert f"ServiceChange:Service/{NS}/fresh" not in found.events


def test_a_log_line_names_its_peer_after_a_host_label():
    from app.modules.rca.topology import hosts_in_log

    thrift = ("Thrift: TSocket::open() connect() <Host: user-service Port: 9090>: "
              "Connection refused")  # fmt: skip
    assert "user-service" in hosts_in_log(thrift)
    assert "cache" in hosts_in_log("failed to connect to cache: timeout")
    assert "db" in hosts_in_log('error host="db" refused')
    assert hosts_in_log("SearchHandler GetProfiles failed") == set()


def test_first_replicaset_of_a_new_deployment_is_not_a_scale_change():
    snap = Snapshot(T0)
    snap.deployments = [deployment("store")]
    snap.replicasets = [rs("store-1", "store", 1, -2, "busybox")]
    snap.events = [
        api_event(
            "Deployment",
            "store",
            "ScalingReplicaSet",
            "Scaled up replica set store-1 from 0 to 1",
            -2,
        ),  # fmt: skip
    ]
    found = run(snap, changes)
    assert f"ScaleChange:Workload/{NS}/store" not in found.events
    # Its creation is a change — a weaker suspect than a rollout of something that was there.
    # AIOpsLab wrong_bin_usage deletes a Deployment and applies it again with another binary:
    # the only trace is a Deployment whose one ReplicaSet is new.
    ev = found.events[f"Rollout:Workload/{NS}/store"]
    assert ev.attrs["created"] is True and ev.attrs["prior_factor"] == changes.CREATED_FACTOR
    assert ev.summary.startswith("Deployment store created")
    assert ev.attrs["images"] == {"app": [None, "busybox"]}


def test_scale_down_soon_after_creation_is_still_a_change():
    """Evaluation 08/10/2026: a Deployment scaled to 0 two minutes after it was
    created lost its ScaleChange (taken for the rollout bringing its RS up)."""
    snap = Snapshot(T0)
    snap.deployments = [deployment("api2")]
    snap.replicasets = [rs("api2-1", "api2", 1, -3, "nginx")]
    snap.events = [
        api_event("Deployment", "api2", "ScalingReplicaSet",
                  "Scaled up replica set api2-1 from 0 to 1", -3),
        api_event("Deployment", "api2", "ScalingReplicaSet",
                  "Scaled down replica set api2-1 from 1 to 0", -1),
    ]  # fmt: skip
    found = run(snap, changes)
    scale = found.events[f"ScaleChange:Workload/{NS}/api2"]
    assert scale.attrs["replicas"] == 0 and scale.start == T0 + timedelta(minutes=-1)
