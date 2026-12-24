"""Changes made by someone — Groot's "developer activities", the usual root cause.

Something CREATED in the window is a weaker suspect than something EDITED (`prior_factor`).
Env VALUES are never copied into evidence, only which names changed; Secrets are metadata only.
"""
# fmt: off

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from app.modules.rca.detectors import Context, Found, hhmm
from app.modules.rca.model import Entity
from app.modules.rca.snapshot import meta, ns_of, parse_time, spec_of, status_of
from app.modules.rca.topology import workload

REVISION = "deployment.kubernetes.io/revision"
HELM_RELEASE = "meta.helm.sh/release-name"
HELM_NAMESPACE = "meta.helm.sh/release-namespace"
CREATED_FACTOR = 0.4
_SCALED = re.compile(
    r"Scaled (?P<dir>up|down) replica set (?P<rs>\S+?)(?: from (?P<from>\d+))? to (?P<to>\d+)")
_KINDS = {k.lower(): k for k in ("Deployment", "StatefulSet", "DaemonSet")}


def _labels(obj: dict[str, Any]) -> dict[str, str]:
    return meta(obj).get("labels") or {}


def _annotations(obj: dict[str, Any]) -> dict[str, str]:
    return meta(obj).get("annotations") or {}


def _pod_spec(obj: dict[str, Any]) -> dict[str, Any]:
    return spec_of(spec_of(obj).get("template") or {})


def _containers(obj: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c.get("name", "?"): c for c in _pod_spec(obj).get("containers") or []}


def diff_templates(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """What changed in the pod template between two ReplicaSets (or revision data)."""
    images, env, resources, command = {}, [], [], []
    for name, c in _containers(new).items():
        prev = _containers(old).get(name)
        if prev is None:
            images[name] = [None, c.get("image")]
            continue
        if prev.get("image") != c.get("image"):
            images[name] = [prev.get("image"), c.get("image")]
        was, now = ({e.get("name"): e for e in x.get("env") or []} for x in (prev, c))
        env += [f"{name}.{k}" for k in sorted({*was, *now}) if was.get(k) != now.get(k)]
        if (prev.get("envFrom") or []) != (c.get("envFrom") or []):
            env.append(f"{name}.envFrom")
        if (prev.get("resources") or {}) != (c.get("resources") or {}):
            resources.append(name)
        if (prev.get("command"), prev.get("args")) != (c.get("command"), c.get("args")):
            command.append(name)
    was, now = ([v.get("name") for v in _pod_spec(x).get("volumes") or []] for x in (old, new))
    return {"images": images, "env_changed": env, "resources_changed": resources,
            "command_changed": command, "volumes_changed": was != now}


def _describe(diff: dict[str, Any]) -> str:
    parts = [f"image {c}: {old or '-'} → {new}" for c, (old, new) in diff["images"].items()]
    for label, names in (("env", diff["env_changed"][:6]), ("resources", diff["resources_changed"]),
                         ("command/args", diff["command_changed"])):
        parts += [f"{label} changed: {', '.join(names)}"] if names else []
    parts += ["volumes changed"] if diff["volumes_changed"] else []
    return "; ".join(parts) or "pod template changed (no image/env/resources difference)"


def _rollouts(ctx: Context, found: Found) -> tuple[dict, dict]:
    """New pod templates: ReplicaSets of a Deployment, ControllerRevisions of the other two.

    Returns ({(ns, new ReplicaSet): creation time}, {(ns, deployment): newest ReplicaSet}).
    """
    # (ns, kind, name) -> its versions: (revision, metadata, object that holds the pod template)
    history = defaultdict(list)
    for o in ctx.objects("replicasets"):
        for owner in meta(o).get("ownerReferences") or []:
            if owner.get("kind") == "Deployment":
                version = _annotations(o).get(REVISION), meta(o), o
                history[ns_of(o), "Deployment", owner["name"]].append(version)
    for o in ctx.objects("controllerrevisions"):
        for owner in meta(o).get("ownerReferences") or []:
            if owner.get("kind") in ("StatefulSet", "DaemonSet"):
                version = o.get("revision"), meta(o), o.get("data") or {}
                history[ns_of(o), owner["kind"], owner["name"]].append(version)

    born, newest = {}, {}
    for (ns, kind, name), versions in history.items():
        versions.sort(key=lambda v: int(v[0] or 0))
        if kind == "Deployment":
            newest[ns, name] = versions[-1][1]["name"]
        previous = None
        for version in versions:
            (revision, m, new), older, previous = version, previous, version
            at = parse_time(m.get("creationTimestamp"))
            if not ctx.in_window(at) or (older is None and kind != "Deployment"):
                continue
            if kind == "Deployment":
                born[ns, m["name"]] = at
            # No older version: created in the window, or deleted and applied again. A change like
            # a rollout, but a weaker suspect.
            created = older is None
            _, old_meta, old = older or (None, {"name": "(none)"}, {})
            diff = diff_templates(old, new)
            what = f"{kind} {name} created" if created else f"New rollout of {name}"
            found.add("Rollout", workload(ns, name, kind), at,
                      f"{what} (revision {revision}): {_describe(diff)}",
                      ("k8s", f"{m['name']} created {hhmm(at)}, previous {old_meta['name']}: "
                       f"{_describe(diff)}", at),
                      created=created, prior_factor=CREATED_FACTOR if created else 1.0,
                      revision=revision, replicaset=m["name"], previous_replicaset=old_meta["name"],
                      previous_images={n: c.get("image") for n, c in _containers(old).items()},
                      image_changed=bool(diff["images"]), **diff)
    return born, newest


def _scales(ctx: Context, found: Found, born: dict, newest: dict) -> None:
    """"kubectl scale" and the like. A rollout also scales: its new ReplicaSet up, the old ones
    down. A real scale changes the newest ReplicaSet, long after it was created."""
    for e in ctx.kevents:
        ns, m = e.namespace or "", _SCALED.search(e.message)
        if (e.reason != "ScalingReplicaSet" or e.kind != "Deployment" or not m
                or not ctx.in_scope(e.namespace) or m["rs"] != newest.get((ns, e.name))):
            continue
        at = born.get((ns, m["rs"]))
        if at and m["dir"] == "up" and e.at - at < timedelta(minutes=5):
            continue  # the rollout bringing its own ReplicaSet up; DOWN is never part of one
        found.add("ScaleChange", workload(ns, e.name, "Deployment"), e.at,
                  f"{e.name} scaled {m['dir']} to {m['to']} replicas",
                  (e.source, f"{e.reason}: {e.message}", e.at),
                  replicas=int(m["to"]), previous=int(m["from"]) if m["from"] else None)


def _edit_time(m: dict[str, Any]) -> tuple[datetime | None, str]:
    """(when, "edited"|"created") from managedFields; edits a couple of seconds after creation
    are the creator finishing its own write."""
    created = parse_time(m.get("creationTimestamp"))
    times = (parse_time(f.get("time")) for f in m.get("managedFields") or [])
    edits = [t for t in times if t and created and t - created > timedelta(seconds=2)]
    return (max(edits), "edited") if edits else (created, "created")


def _config_changes(ctx: Context, found: Found) -> None:
    """Edited (or created) ConfigMaps and Secrets that some pod uses."""
    objects = [("ConfigMap", o) for o in ctx.objects("configmaps")]
    objects += [("Secret", o) for o in ctx.objects("secret_metadata")
                if _labels(o).get("owner") != "helm"]
    for kind, o in objects:
        m, (at, how) = meta(o), _edit_time(meta(o))
        entity = Entity(kind, ns_of(o), m.get("name") or "")
        if (entity.name == "kube-root-ca.crt" or entity.key not in ctx.topo.entities
                or not ctx.in_window(at)):
            continue
        text, attrs = f"{kind} {entity.namespace}/{entity.name} {how} {hhmm(at)}", {}
        if kind == "ConfigMap":
            attrs["keys"] = sorted(o.get("data") or {})
            text += "; keys: " + ", ".join(attrs["keys"][:10])
        else:
            by = sorted({f.get("manager") or "" for f in m.get("managedFields") or []} - {""})
            text += f" by {', '.join(by) or 'unknown'} (metadata only)"
        found.add("SecretChange" if kind == "Secret" else "ConfigChange", entity, at,
                  f"{kind} {entity.name} was {how} at {hhmm(at)}", ("k8s", text, at), how=how,
                  **attrs, prior_factor=CREATED_FACTOR if how == "created" else 1.0)


def _unexposed_target_ports(ctx: Context, svc: dict[str, Any]) -> list[Any]:
    """targetPorts of the Service that no container of its pods declares (declaring is optional:
    nothing is judged when the pods declare none)."""
    selector = (spec_of(svc).get("selector") or {}).items()
    pods = [p for p in ctx.objects("pods") if selector and ns_of(p) == ns_of(svc)
            and selector <= _labels(p).items()]
    ports = [port for p in pods for c in spec_of(p).get("containers") or []
             for port in c.get("ports") or []]
    declared = {p[k] for p in ports for k in ("containerPort", "name") if p.get(k) is not None}
    wanted = [p.get("targetPort", p.get("port")) for p in spec_of(svc).get("ports") or []]
    return [t for t in wanted if t is not None and t not in declared] if declared else []


def _service_changes(ctx: Context, found: Found) -> None:
    """A Service edited after its creation: its ports or selector now point somewhere else."""
    for svc in ctx.objects("services"):
        name, (at, how) = meta(svc)["name"], _edit_time(meta(svc))
        if how != "edited" or not ctx.in_window(at):
            continue
        ports = [f"{p.get('port')}->{p.get('targetPort', p.get('port'))}"
                 for p in spec_of(svc).get("ports") or []]
        bad = _unexposed_target_ports(ctx, svc)
        text = f"Service {name} was edited at {hhmm(at)}; ports {', '.join(ports) or '-'}"
        if bad:
            text += f"; targetPort {', '.join(map(str, bad))} is not a port of its pods"
        found.add("ServiceChange", Entity("Service", ns_of(svc), name), at, text,
                  ("k8s", text, at), severity="warning" if bad else "info", ports=ports,
                  unexposed_target_ports=bad)


def _entity(kind: str, ns: str, name: str) -> Entity | None:
    """What a sync, release or approval changed; None for a kind the rules don't cover."""
    if kind.lower() in _KINDS:
        return workload(ns, name, _KINDS[kind.lower()])
    return Entity(kind, ns, name) if kind in ("ConfigMap", "Pod") else None


def _gitops_syncs(ctx: Context, found: Found) -> None:
    for app in ctx.snap.argocd_apps:
        name, status = meta(app).get("name"), status_of(app)
        syncs = [h for h in status.get("history") or []
                 if ctx.in_window(parse_time(h.get("deployedAt")))]
        if not syncs:
            continue
        last = max(syncs, key=lambda h: h["deployedAt"])
        at = ctx.time(last["deployedAt"])
        # Multi-source Applications record `revisions` (one per source) instead.
        revision = str(last.get("revision") or (last.get("revisions") or ["?"])[0] or "?")[:12]
        for r in status.get("resources") or []:
            entity = _entity(r.get("kind", ""), r.get("namespace") or "", r.get("name", ""))
            if entity and entity.kind != "Pod" and ctx.in_scope(entity.namespace):
                found.add("GitOpsSync", entity, at,
                          f"Argo CD application {name} synced revision {revision}",
                          ("argocd", f"Application {name}: revision {revision} deployed at "
                           f"{hhmm(at)} ({len(syncs)} sync(s) in the window)", at),
                          application=name, revision=revision)


def _helm_releases(ctx: Context, found: Found) -> None:
    # (namespace, release) -> newest revision created in the window
    upgrades: dict[tuple[str, str], tuple[int, datetime, str]] = {}
    for s in ctx.snap.secret_metadata:
        labels, at = _labels(s), parse_time(meta(s).get("creationTimestamp"))
        if labels.get("owner") == "helm" and ctx.in_window(at):
            key, version = (ns_of(s), labels.get("name") or ""), int(labels.get("version") or 0)
            if key not in upgrades or version > upgrades[key][0]:
                upgrades[key] = (version, at, labels.get("status") or "?")
    for kind in (*_KINDS.values(), "ConfigMap"):
        for obj in ctx.objects(f"{kind.lower()}s"):
            ns = _annotations(obj).get(HELM_NAMESPACE) or ns_of(obj)
            release = _annotations(obj).get(HELM_RELEASE) or ""
            if (ns, release) not in upgrades:
                continue
            version, at, state = upgrades[ns, release]
            found.add("HelmRelease", _entity(kind, ns_of(obj), meta(obj)["name"]), at,
                      f"Helm release {release} moved to revision {version} ({state})",
                      ("helm", f"release {ns}/{release} revision {version} {state} at {hhmm(at)} "
                       "(from Helm's release record, metadata only)", at),
                      release=release, release_namespace=ns, version=version,
                      prior_factor=CREATED_FACTOR if version == 1 else 1.0)


def _approvals(ctx: Context, found: Found) -> None:
    """Changes K8s-Hub itself applied after approval."""
    for a in ctx.approvals:
        at, title = a.get("executed_at"), a.get("title", "")
        kind, _, name = (a.get("target") or "").split(",")[0].strip().partition("/")
        entity = _entity(kind, a.get("namespace") or "", name)
        if entity and name and ctx.in_window(at) and ctx.in_scope(entity.namespace):
            found.add("ApprovalExecuted", entity, at, f"Approved change applied: {title}",
                      ("approvals", f"{title} — requested by {a.get('requested_by_email')}, "
                       f"approved by {a.get('decided_by_email')}, {a.get('status')} at "
                       f"{hhmm(at)}", at), approval_id=str(a.get("id")), action=a.get("kind"))


async def detect(ctx: Context, found: Found) -> None:
    _scales(ctx, found, *_rollouts(ctx, found))
    for find in (_config_changes, _service_changes, _gitops_syncs, _helm_releases, _approvals):
        find(ctx, found)
