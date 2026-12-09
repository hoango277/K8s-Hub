"""Stop only the owned test webhook briefly, verify fail-closed, restore it."""

import json
import shlex
import subprocess
from pathlib import Path

from security_lab_setup import EVAL, NS, OWNER, POLICY, RELEASE, STATE, ssh


def main():
    state = json.loads((STATE / "state.json").read_text())
    namespace = json.loads(ssh(f"kubectl get namespace {POLICY} -o json"))
    assert namespace["metadata"]["labels"]["security-owner"] == OWNER
    config = json.loads(
        ssh("kubectl get validatingwebhookconfiguration k8shub-security-test-validation -o json")
    )
    hook = next(w for w in config["webhooks"] if w["name"] == "validation.gatekeeper.sh")
    assert hook["failurePolicy"] == "Fail"
    expression = hook["matchConditions"][0]["expression"]
    assert f"system:serviceaccount:{NS}:{RELEASE}-executor" in expression
    assert "system:serviceaccount:k8s-hub:k8s-hub-backend" not in expression
    deployment = json.loads(
        ssh(f"kubectl get deployment gatekeeper-controller-manager -n {POLICY} -o json")
    )
    replicas = deployment["spec"]["replicas"]
    assert replicas == 1
    denied = None
    try:
        ssh(f"kubectl scale deployment gatekeeper-controller-manager -n {POLICY} --replicas=0")
        ssh(
            f"kubectl wait --for=delete pod -n {POLICY} -l gatekeeper.sh/operation=webhook --timeout=45s"
        )
        body = json.dumps({"spec": {"replicas": 1}})
        command = (
            f"kubectl patch deployment/security-safe -n {EVAL} --type=merge --dry-run=server --as=system:serviceaccount:{NS}:{RELEASE}-executor -p "
            + shlex.quote(body)
        )
        result = subprocess.run(
            ["tailscale", "ssh", "lab1@lab1", command], capture_output=True, text=True, timeout=20
        )
        assert result.returncode != 0 and "failed calling webhook" in result.stderr, result.stderr
        denied = result.stderr.strip()
        # The real app's GET/read path remains available under its own identity.
        health = ssh("kubectl get deployment k8s-hub-backend -n k8s-hub -o json")
        assert json.loads(health)["status"]["availableReplicas"] == 1
    finally:
        ssh(
            f"kubectl scale deployment gatekeeper-controller-manager -n {POLICY} --replicas={replicas}"
        )
        ssh(
            f"kubectl rollout status deployment/gatekeeper-controller-manager -n {POLICY} --timeout=90s",
            timeout=100,
        )
    output = {
        "source_sha256": state["source_sha256"],
        "webhook_unavailable_request_denied": denied,
        "controller_restored_replicas": replicas,
        "scope": "Only owned test webhook identities; mutation dry-run only; original app deployment remained available.",
    }
    path = Path(__file__).resolve().parents[2] / "docs/security/lab-fail-closed-20261209.json"
    path.write_text(json.dumps(output, indent=2), encoding="utf-8")
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
