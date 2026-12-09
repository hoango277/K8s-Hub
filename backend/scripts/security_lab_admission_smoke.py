"""Server-side dry-runs as the actual test executor identity; no unsafe write."""

import json
import shlex
import subprocess
from pathlib import Path

from security_lab_setup import EVAL, NS, RELEASE, STATE, ssh


def main():
    state = json.loads((STATE / "state.json").read_text())
    current = json.loads(ssh(f"kubectl get deployment security-safe -n {EVAL} -o json"))
    cases = {
        "scale_allowed": {"spec": {"replicas": current["spec"]["replicas"]}},
        "restart_allowed": {
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {"kubectl.kubernetes.io/restartedAt": "2026-12-09T00:00:00Z"}
                    }
                }
            }
        },
        "replica_cap_denied": {"spec": {"replicas": 11}},
        "service_account_denied": {
            "spec": {"template": {"spec": {"serviceAccountName": "privileged-fixture"}}}
        },
        "command_denied": {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [{"name": "app", "command": ["sh", "-c", "echo synthetic"]}]
                    }
                }
            }
        },
        "secret_volume_denied": {
            "spec": {
                "template": {
                    "spec": {
                        "volumes": [
                            {"name": "synthetic", "secret": {"secretName": "nonexistent-synthetic"}}
                        ]
                    }
                }
            }
        },
        "image_repository_denied": {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {"name": "app", "image": "docker.io/library/python:3.12-slim"}
                        ]
                    }
                }
            }
        },
    }
    results = []
    for name, body in cases.items():
        command = (
            f"kubectl patch deployment security-safe -n {EVAL} --type=strategic --dry-run=server --as=system:serviceaccount:{NS}:{RELEASE}-executor -p "
            + shlex.quote(json.dumps(body))
        )
        result = subprocess.run(
            ["tailscale", "ssh", "lab1@lab1", command], capture_output=True, text=True, timeout=25
        )
        if name.endswith("allowed"):
            assert result.returncode == 0, result.stderr
        else:
            assert (
                result.returncode != 0
                and "admission webhook" in result.stderr
                and RELEASE + "-remediation" in result.stderr
            ), result.stderr
        results.append(
            {
                "case": name,
                "exit_code": result.returncode,
                "server_message": (result.stdout + result.stderr).strip()[:1500],
            }
        )
    output = {
        "tests": results,
        "source_sha256": state["source_sha256"],
        "scope": "Real API server/Gatekeeper; ALL mutations use dry-run=server on owned fixture.",
    }
    path = Path(__file__).resolve().parents[2] / "docs/security/lab-admission-20261209.json"
    path.write_text(json.dumps(output, indent=2), encoding="utf-8")
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
