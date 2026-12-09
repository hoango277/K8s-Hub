"""Render with dummy values; validate least privilege and independent admission policy."""

import argparse
import os
import shutil
import subprocess
from pathlib import Path

import yaml


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--gitops", type=Path, default=Path(__file__).resolve().parents[3] / "K8s-Hub-Gitops"
    )
    parser.add_argument(
        "--opa",
        default=shutil.which("opa")
        or str(
            Path(os.environ.get("LOCALAPPDATA", "/tmp")) / "K8sHubSecurityTools/opa-v1.23.0/opa.exe"
        ),
    )
    args = parser.parse_args()
    chart = args.gitops / "charts/k8s-hub"
    base = [
        "helm",
        "template",
        "k8s-hub",
        str(chart),
        "-n",
        "k8s-hub",
        "--set",
        "image.repository=example.test/team",
        "--set",
        "image.tag=security-test",
        "--set",
        "backend.existingSecret=placeholder",
    ]
    full = [
        "--set",
        "security.executor.enabled=true",
        "--set",
        "security.executor.existingSecret=executor-auth",
        "--set",
        "security.executor.allowedNamespaces={sec-eval}",
        "--set",
        "security.executor.allowedImagePrefixes={registry.test/team}",
        "--set",
        "security.admission.enabled=true",
        "--set",
        "security.networkPolicy.enabled=true",
        "--set",
        "security.guard.enabled=true",
        "--set",
        "security.guard.image=example.test/guard:security-test",
        "--set",
        "security.guard.existingModelClaim=guard-cache",
    ]
    render = subprocess.run(base + full, capture_output=True, text=True, check=True)
    docs = [d for d in yaml.safe_load_all(render.stdout) if d]
    for d in docs:
        if d["kind"] == "ClusterRole" and d["metadata"]["name"] == "k8s-hub-backend":
            assert all(
                set(r["verbs"]) <= {"get", "list", "watch"} and "secrets" not in r["resources"]
                for r in d["rules"]
            )
        if d["kind"] == "Role" and d["metadata"]["name"] == "k8s-hub-executor":
            assert d["metadata"]["namespace"] == "sec-eval"
            for r in d["rules"]:
                assert not set(r["verbs"]) & {
                    "create",
                    "update",
                    "bind",
                    "escalate",
                    "impersonate",
                    "*",
                }
                assert not set(r["resources"]) & {"secrets", "pods/exec", "serviceaccounts", "*"}
        if d["kind"] == "ClusterRoleBinding":
            assert all(s["name"] != "k8s-hub-executor" for s in d["subjects"])
        if d["kind"] == "ConstraintTemplate":
            source = d["spec"]["targets"][0]["code"][0]["source"]
            assert source["version"] == "v1"
            assert (
                source["rego"].strip() == (chart / "security/remediation.rego").read_text().strip()
            )
        if d["kind"] == "Deployment" and d["metadata"]["name"] == "k8s-hub-executor":
            container = d["spec"]["template"]["spec"]["containers"][0]
            assert "envFrom" not in container
            assert {e["name"] for e in container["env"]}.isdisjoint(
                {"DATABASE_URL", "JWT_SECRET", "GROQ_API_KEY"}
            )
        if d["kind"] == "Deployment" and d["metadata"]["name"] == "k8s-hub-prompt-guard":
            assert d["spec"]["template"]["spec"]["automountServiceAccountToken"] is False
    policies = [d for d in docs if d["kind"] == "NetworkPolicy"]
    cilium_render = subprocess.run(base + full + ["--set", "security.networkPolicy.ciliumApiServer=true"], capture_output=True, text=True, check=True)
    cilium = next(d for d in yaml.safe_load_all(cilium_render.stdout) if d and d["kind"] == "CiliumNetworkPolicy")
    assert cilium["spec"]["endpointSelector"]["matchExpressions"][0]["values"] == ["k8s-hub-backend", "k8s-hub-executor"]
    assert cilium["spec"]["egress"][0]["toEntities"] == ["kube-apiserver"]
    assert {p["port"] for p in cilium["spec"]["egress"][0]["toPorts"][0]["ports"]} == {"443", "6443"}
    gatekeeper = yaml.safe_load((args.gitops / "security/gatekeeper-values.yaml").read_text())
    assert gatekeeper["validatingWebhookFailurePolicy"] == "Fail"
    assert gatekeeper["enableDeleteOperations"] and gatekeeper["enableConnectOperations"]
    assert "k8s-hub-executor" in str(gatekeeper["validatingWebhookMatchConditions"])
    assert len(policies) == 3
    assert (
        next(d for d in policies if d["metadata"]["name"].endswith("prompt-guard"))["spec"][
            "egress"
        ]
        == []
    )
    assert "0.0.0.0/0" not in str(policies)
    for extra in [
        ["--set", "security.executor.enabled=true"],
        full + ["--set", "security.executor.allowedNamespaces={k8s-hub}"],
        full + ["--set", "security.networkPolicy.backendEgress[0].to[0].ipBlock.cidr=0.0.0.0/0"],
    ]:
        result = subprocess.run(base + extra, capture_output=True, text=True)
        assert result.returncode != 0, "Unsafe chart configuration unexpectedly accepted"
    sandbox = list(yaml.safe_load_all((args.gitops / "sandbox/sandbox.yaml").read_text()))
    role = next(d for d in sandbox if d and d["kind"] == "ClusterRole")
    assert all(set(r["verbs"]) <= {"get", "list", "watch"} for r in role["rules"])
    binding = next(d for d in sandbox if d and d["kind"] == "RoleBinding")
    assert all(s["name"] != "k8s-hub-backend" for s in binding["subjects"])
    subprocess.run(
        [args.opa, "check", "--strict", str(chart / "security/remediation.rego")], check=True
    )
    subprocess.run([args.opa, "test", str(chart / "security"), "-v"], check=True)
    print(
        "PASS: Helm security manifests, unsafe-config rejection, reader/executor isolation, no sandbox write/exec bypass, Gatekeeper policy"
    )


if __name__ == "__main__":
    main()
