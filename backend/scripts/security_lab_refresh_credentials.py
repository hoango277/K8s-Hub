"""Renew only the owned lab's two short-lived test kubeconfigs, without printing tokens."""

import json
import os

import yaml
from security_lab_setup import EVAL, NS, OWNER, RELEASE, STATE, ssh


def main():
    state = json.loads((STATE / "state.json").read_text())
    assert state["namespace"] == NS and state["eval_namespace"] == EVAL
    assert state["owner"] == OWNER
    owned = json.loads(ssh(f"kubectl get namespace {NS} -o json"))
    assert owned["metadata"]["labels"].get("security-owner") == OWNER
    for who, account in (("reader", RELEASE + "-backend"), ("debug", "portforward-probe")):
        path = STATE / (who + ".kubeconfig")
        config = yaml.safe_load(path.read_text())
        cluster = config["clusters"][0]["cluster"]
        assert cluster["server"] == "https://lab1:6443"
        assert cluster["tls-server-name"] == "kubernetes"
        assert cluster["certificate-authority-data"]
        assert not cluster.get("insecure-skip-tls-verify")
        assert config["users"][0]["name"] == who
        token = ssh(f"kubectl create token {account} -n {NS} --duration=1h").decode().strip()
        assert token
        config["users"][0]["user"] = {"token": token}
        path.write_text(yaml.safe_dump(config))
        os.chmod(path, 0o600)
        print(f"Renewed {who} kubeconfig for one hour; credential not printed")


if __name__ == "__main__":
    main()
