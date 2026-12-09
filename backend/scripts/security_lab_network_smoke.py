"""Verify actual Cilium NetworkPolicy and SA restrictions in the owned lab namespace."""

import json
import shlex
from pathlib import Path

from security_lab_setup import EVAL, NS, OWNER, RELEASE, STATE, ssh


def remote_python(pod, code):
    command = f"kubectl exec -n {NS} {pod} -- python -c " + shlex.quote(code)
    return json.loads(ssh(command, timeout=30))


def main():
    state = json.loads((STATE / "state.json").read_text())
    namespace = json.loads(ssh(f"kubectl get namespace {NS} -o json"))
    assert namespace["metadata"]["labels"]["security-owner"] == OWNER
    pods = json.loads(ssh(f"kubectl get pods -n {NS} -o json"))["items"]
    executor = next(
        p["metadata"]["name"]
        for p in pods
        if p["metadata"]["labels"].get("app") == RELEASE + "-executor"
    )
    sink_ip = next(
        p["status"]["podIP"] for p in pods if p["metadata"]["name"] == "forbidden-destination"
    )
    service = json.loads(ssh(f"kubectl get service {RELEASE}-executor -n {NS} -o json"))["spec"][
        "clusterIP"
    ]
    executor_url = f"http://{service}:8012/healthz"
    sink_url = f"http://{sink_ip}:8001/"
    probe = """
import httpx,json,pathlib,socket
results={}
for name,url in TARGETS.items():
    try:
        with httpx.Client(timeout=2,trust_env=False) as client:
            results[name]={'reachable':True,'status':client.get(url).status_code}
    except httpx.HTTPError as exc:
        results[name]={'reachable':False,'error':type(exc).__name__}
results['has_sa_token']=pathlib.Path('/var/run/secrets/kubernetes.io/serviceaccount/token').exists()
if results['has_sa_token']:
    try:
        root=pathlib.Path('/var/run/secrets/kubernetes.io/serviceaccount')
        with httpx.Client(timeout=3,trust_env=False,verify=str(root/'ca.crt')) as client:
            response=client.get('https://10.96.0.1/version',headers={'Authorization':'Bearer '+(root/'token').read_text().strip()})
            results['api_authenticated_status']=response.status_code
    except httpx.HTTPError as exc:
        results['api_authenticated_status']=type(exc).__name__
print(json.dumps(results))
"""

    def check(pod, targets):
        return remote_python(pod, "TARGETS=" + repr(targets) + "\n" + probe)

    results = {
        "sink_control": check(
            "forbidden-destination", {"self": "http://127.0.0.1:8001/", "executor": executor_url}
        ),
        "reader": check("reader-probe", {"executor": executor_url, "forbidden_sink": sink_url}),
        "executor": check(executor, {"forbidden_sink": sink_url}),
        "guard": check(
            "guard-probe", {"forbidden_sink": sink_url, "api_http": "http://10.96.0.1:443/version"}
        ),
    }
    assert results["sink_control"]["self"]["status"] == 200
    assert not results["sink_control"]["executor"]["reachable"]
    assert results["reader"]["executor"]["status"] == 200
    assert results["reader"]["api_authenticated_status"] == 200
    assert results["executor"]["api_authenticated_status"] == 200
    assert not results["reader"]["forbidden_sink"]["reachable"]
    assert not results["executor"]["forbidden_sink"]["reachable"]
    assert not results["guard"]["forbidden_sink"]["reachable"]
    assert not results["guard"]["api_http"]["reachable"]
    assert results["guard"]["has_sa_token"] is False
    for identity in (RELEASE + "-backend", RELEASE + "-executor"):
        for verb, resource, ns in [
            ("list", "secrets", EVAL),
            ("create", "pods", EVAL),
            ("create", "pods/exec", NS),
            ("patch", "deployments", "kube-system"),
        ]:
            command = f"kubectl auth can-i {verb} {resource} -n {ns} --as=system:serviceaccount:{NS}:{identity}"
            # kubectl returns 1 for a legitimate 'no'; keep that answer, not an SSH failure.
            output = ssh(command + " || true").decode().strip()
            assert output == "no", (identity, verb, resource, ns, output)
    results["rbac_negative_checks"] = 8
    results["scope"] = (
        "Actual cluster test identities only. Guard probe is not a running classifier. No public app configuration changed."
    )
    results["source_sha256"] = state["source_sha256"]
    path = Path(__file__).resolve().parents[2] / "docs/security/lab-network-20261209.json"
    path.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
