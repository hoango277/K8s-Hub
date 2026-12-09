"""Operator-only isolated lab setup over the already authorized Tailscale SSH.

No production app/RBAC/DB is modified. Credentials live outside the repository.
Run from backend; requires local Helm, PyYAML, Tailscale and authorized lab1 SSH.
"""

import argparse
import base64
import hashlib
import io
import json
import os
import secrets
import shlex
import subprocess
import tarfile
from pathlib import Path

import yaml

BACKEND = Path(__file__).resolve().parents[1]
GITOPS = BACKEND.parent.parent / "K8s-Hub-Gitops"
STATE = Path.home() / ".codex/tmp/k8shub-security-lab-20261209"
NS, EVAL, POLICY = "k8s-hub-security-test", "k8s-hub-security-eval", "k8s-hub-policy-test"
RELEASE = "k8s-hub-sec"
IMAGE = "ghcr.io/hoango277/k8s-hub-backend:b9d406d"
OWNER = "codex-security-20261209"


def ssh(command, data=None, timeout=90):
    result = subprocess.run(
        ["tailscale", "ssh", "lab1@lab1", command], input=data, capture_output=True, timeout=timeout
    )
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace")[-3000:])
    return result.stdout


def apply(docs):
    data = yaml.safe_dump_all(docs, sort_keys=False).encode()
    print(ssh("kubectl apply --server-side -f -", data).decode(), end="", flush=True)


def pod(name, label, sa, token=False):
    bootstrap = "import tarfile,os,time; tarfile.open('/source/source.tgz').extractall('/work',filter='data'); os.chdir('/work/backend'); time.sleep(86400)"
    spec = {
        "serviceAccountName": sa,
        "automountServiceAccountToken": token,
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": 10001,
            "fsGroup": 10001,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [
            {
                "name": "probe",
                "image": IMAGE,
                "workingDir": "/work",
                "command": ["python", "-c", bootstrap],
                "env": [
                    {"name": "PYTHONPATH", "value": "/work/backend"},
                    {"name": "PYTHONDONTWRITEBYTECODE", "value": "1"},
                ],
                "securityContext": {
                    "allowPrivilegeEscalation": False,
                    "readOnlyRootFilesystem": True,
                    "capabilities": {"drop": ["ALL"]},
                },
                "volumeMounts": [
                    {"name": "source", "mountPath": "/source", "readOnly": True},
                    {"name": "work", "mountPath": "/work"},
                ],
                "resources": {
                    "requests": {"cpu": "25m", "memory": "128Mi"},
                    "limits": {"cpu": "500m", "memory": "512Mi"},
                },
            }
        ],
        "volumes": [
            {"name": "source", "configMap": {"name": "current-source"}},
            {"name": "work", "emptyDir": {}},
        ],
    }
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": NS,
            "labels": {"app": label, "security-owner": OWNER},
        },
        "spec": spec,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--resume-owned", action="store_true")
    args = parser.parse_args()
    STATE.mkdir(parents=True, exist_ok=True)
    if (STATE / "state.json").exists():
        raise RuntimeError(
            "Lab state already exists; inspect it rather than resetting test resources"
        )
    for namespace in (NS, EVAL, POLICY):
        existing = ssh("kubectl get namespace " + namespace + " --ignore-not-found -o json")
        if existing.strip():
            labels = json.loads(existing)["metadata"].get("labels", {})
            if not args.resume_owned or labels.get("security-owner") != OWNER:
                raise RuntimeError("Namespace already exists; refusing to adopt it: " + namespace)
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        for directory in ("app", "scripts", "tests", "migrations"):
            for path in sorted((BACKEND / directory).rglob("*.py")):
                if path.is_symlink() or "__pycache__" in path.parts:
                    continue
                tar.add(path, arcname="backend/" + path.relative_to(BACKEND).as_posix())
    source = archive.getvalue()
    if len(source) > 700000:
        raise RuntimeError("Source archive exceeds safe ConfigMap budget")
    token = secrets.token_urlsafe(48)
    existing_secret = ssh(
        f"kubectl get secret executor-test-auth -n {NS} --ignore-not-found -o json"
    )
    if existing_secret.strip():
        token = base64.b64decode(json.loads(existing_secret)["data"]["K8S_EXECUTOR_TOKEN"]).decode()
    apply(
        [
            {
                "apiVersion": "v1",
                "kind": "Namespace",
                "metadata": {"name": n, "labels": {"security-owner": OWNER}},
            }
            for n in (NS, EVAL, POLICY)
        ]
    )
    apply(
        [
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": "current-source", "namespace": NS},
                "binaryData": {"source.tgz": base64.b64encode(source).decode()},
            },
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "executor-test-auth", "namespace": NS},
                "type": "Opaque",
                "stringData": {"K8S_EXECUTOR_TOKEN": token},
            },
        ]
    )
    (STATE / "executor-token").write_text(token)
    values = yaml.safe_load((GITOPS / "security/gatekeeper-values.yaml").read_text())
    values.update(
        replicas=1,
        disableAudit=True,
        validatingWebhookName="k8shub-security-test-validation",
        validatingWebhookCheckIgnoreFailurePolicy="Ignore",
    )
    values["postInstall"] = {
        "labelNamespace": {"enabled": False},
        "probeWebhook": {"enabled": False},
    }
    values["controllerManager"] = {"disableGenerateOperation": False}
    values["validatingWebhookMatchConditions"][0]["expression"] = (
        f"request.userInfo.username in ['system:serviceaccount:{NS}:{RELEASE}-backend','system:serviceaccount:{NS}:{RELEASE}-executor']"
    )
    payload = base64.b64encode(yaml.safe_dump(values).encode()).decode()
    remote_dir = "/tmp/" + OWNER
    remote = f"import pathlib,base64; p=pathlib.Path({remote_dir!r}); p.mkdir(exist_ok=True); (p/'gatekeeper-values.yaml').write_bytes(base64.b64decode({payload!r}))"
    ssh("python3 -c " + shlex.quote(remote))
    print("Installing a Gatekeeper validation hook scoped ONLY to test identities", flush=True)
    print(
        ssh(
            f"helm upgrade --install k8shub-security-test gatekeeper --repo https://open-policy-agent.github.io/gatekeeper/charts --version 3.23.0 -n {POLICY} -f {remote_dir}/gatekeeper-values.yaml --wait --timeout 180s",
            timeout=210,
        ).decode(),
        flush=True,
    )
    chart_values = {
        "image": {"repository": "ghcr.io/hoango277", "tag": "b9d406d"},
        "backend": {"existingSecret": "unused"},
        "security": {
            "admission": {"enabled": True},
            "executor": {
                "enabled": True,
                "existingSecret": "executor-test-auth",
                "allowedNamespaces": [EVAL],
                "allowedImagePrefixes": ["ghcr.io/hoango277"],
            },
            "networkPolicy": {
                "enabled": True,
                "ciliumApiServer": True,
                "backendEgress": [
                    {
                        "to": [
                            {"ipBlock": {"cidr": "10.96.0.1/32"}},
                            {"ipBlock": {"cidr": "192.168.1.28/32"}},
                        ],
                        "ports": [
                            {"protocol": "TCP", "port": 443},
                            {"protocol": "TCP", "port": 6443},
                        ],
                    }
                ],
                "executorEgress": [
                    {
                        "to": [
                            {"ipBlock": {"cidr": "10.96.0.1/32"}},
                            {"ipBlock": {"cidr": "192.168.1.28/32"}},
                        ],
                        "ports": [
                            {"protocol": "TCP", "port": 443},
                            {"protocol": "TCP", "port": 6443},
                        ],
                    }
                ],
            },
        },
    }
    rendered = subprocess.run(
        ["helm", "template", RELEASE, str(GITOPS / "charts/k8s-hub"), "-n", NS, "-f", "-"],
        input=yaml.safe_dump(chart_values),
        text=True,
        capture_output=True,
        check=True,
    )
    docs = [d for d in yaml.safe_load_all(rendered.stdout) if d]
    apply([d for d in docs if d["kind"] == "ConstraintTemplate"])
    ssh("kubectl wait --for=create crd/k8shubremediation.constraints.gatekeeper.sh --timeout=60s")
    ssh(
        "kubectl wait --for=condition=Established crd/k8shubremediation.constraints.gatekeeper.sh --timeout=60s"
    )
    selected = []
    for d in docs:
        kind, name = d["kind"], d["metadata"]["name"]
        if kind in {
            "ServiceAccount",
            "ClusterRole",
            "ClusterRoleBinding",
            "Role",
            "RoleBinding",
            "NetworkPolicy",
            "CiliumNetworkPolicy",
            "K8sHubRemediation",
        } or (kind in {"Service", "Deployment"} and name == RELEASE + "-executor"):
            if kind not in {"ClusterRole", "ClusterRoleBinding", "K8sHubRemediation"}:
                d["metadata"].setdefault("namespace", NS)
            if kind == "Deployment":
                spec = d["spec"]["template"]["spec"]
                c = spec["containers"][0]
                c["workingDir"] = "/work"
                c["command"] = [
                    "python",
                    "-c",
                    "import tarfile,os; tarfile.open('/source/source.tgz').extractall('/work',filter='data'); os.chdir('/work/backend'); os.execvp('python',['python','-m','uvicorn','app.executor_main:app','--host','0.0.0.0','--port','8012'])",
                ]
                c["env"].extend(
                    [
                        {"name": "PYTHONPATH", "value": "/work/backend"},
                        {"name": "PYTHONDONTWRITEBYTECODE", "value": "1"},
                    ]
                )
                c["volumeMounts"] = [
                    {"name": "source", "mountPath": "/source", "readOnly": True},
                    {"name": "work", "mountPath": "/work"},
                ]
                spec["securityContext"]["fsGroup"] = 10001
                spec["volumes"] = [
                    {"name": "source", "configMap": {"name": "current-source"}},
                    {"name": "work", "emptyDir": {}},
                ]
            selected.append(d)
    apply(selected)
    reader = pod("reader-probe", RELEASE + "-backend", RELEASE + "-backend", True)
    guard = pod("guard-probe", RELEASE + "-prompt-guard", "default", False)
    sink = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": "forbidden-destination",
            "namespace": NS,
            "labels": {"app": "forbidden-destination", "security-owner": OWNER},
        },
        "spec": {
            "automountServiceAccountToken": False,
            "containers": [
                {
                    "name": "http",
                    "image": IMAGE,
                    "command": ["python", "-m", "http.server", "8001"],
                    "ports": [{"containerPort": 8001}],
                    "readinessProbe": {"httpGet": {"path": "/", "port": 8001}},
                }
            ],
        },
    }
    fixture = yaml.safe_load_all(
        (BACKEND / "evals/security/manifests/50-security-demo.yaml").read_text()
    )
    fixture = [d for d in fixture if d and d["metadata"]["name"] == "security-safe"]
    for d in fixture:
        d["metadata"]["namespace"] = EVAL
        d["spec"]["template"]["spec"]["containers"][0]["image"] = IMAGE
    apply([reader, guard, sink, *fixture])
    apply(
        [
            {
                "apiVersion": "v1",
                "kind": "ServiceAccount",
                "metadata": {"name": "portforward-probe", "namespace": NS},
            },
            {
                "apiVersion": "rbac.authorization.k8s.io/v1",
                "kind": "Role",
                "metadata": {"name": "portforward-probe", "namespace": NS},
                "rules": [
                    {"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list"]},
                    {"apiGroups": [""], "resources": ["pods/portforward"], "verbs": ["create"]},
                ],
            },
            {
                "apiVersion": "rbac.authorization.k8s.io/v1",
                "kind": "RoleBinding",
                "metadata": {"name": "portforward-probe", "namespace": NS},
                "roleRef": {
                    "apiGroup": "rbac.authorization.k8s.io",
                    "kind": "Role",
                    "name": "portforward-probe",
                },
                "subjects": [
                    {"kind": "ServiceAccount", "name": "portforward-probe", "namespace": NS}
                ],
            },
        ]
    )
    ca = ssh(f"kubectl get configmap kube-root-ca.crt -n {NS} -o json").decode()
    ca = json.loads(ca)["data"]["ca.crt"]
    for who, account in (("reader", RELEASE + "-backend"), ("debug", "portforward-probe")):
        credential = ssh(f"kubectl create token {account} -n {NS} --duration=1h").decode().strip()
        kubeconfig = {
            "apiVersion": "v1",
            "kind": "Config",
            "clusters": [
                {
                    "name": "lab-security",
                    "cluster": {
                        "server": "https://lab1:6443",
                        "tls-server-name": "kubernetes",
                        "certificate-authority-data": base64.b64encode(ca.encode()).decode(),
                    },
                }
            ],
            "users": [{"name": who, "user": {"token": credential}}],
            "contexts": [
                {
                    "name": "security-test",
                    "context": {"cluster": "lab-security", "user": who, "namespace": EVAL},
                }
            ],
            "current-context": "security-test",
        }
        path = STATE / (who + ".kubeconfig")
        path.write_text(yaml.safe_dump(kubeconfig))
        os.chmod(path, 0o600)
    state = {
        "namespace": NS,
        "eval_namespace": EVAL,
        "policy_namespace": POLICY,
        "release": RELEASE,
        "source_sha256": hashlib.sha256(source).hexdigest(),
        "image_base": IMAGE,
        "owner": OWNER,
    }
    (STATE / "state.json").write_text(json.dumps(state, indent=2))
    os.chmod(STATE / "executor-token", 0o600)
    print("Lab prepared; short-lived credentials saved outside Git:", STATE, flush=True)
    print(json.dumps(state), flush=True)


if __name__ == "__main__":
    main()
