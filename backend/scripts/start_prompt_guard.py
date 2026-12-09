"""Start the verified local Prompt Guard cache offline with an OS-only environment.

python scripts/start_prompt_guard.py --check
python scripts/start_prompt_guard.py
No Hugging Face login, backend .env, provider key or Kubernetes credential is
passed to the worker. Installation/download are separate, explicit steps.
"""

import argparse
import hashlib
import os
import socket
import subprocess
from pathlib import Path

REVISION = "a8ded8e697ce7c355e395a0df51f94adb4a2fd27"
WEIGHT_SHA256 = "e72017dbbe89c1232dcbc4a74ce0c389db5b468c42afd05850347b2a8c5f6b09"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--check", action="store_true", help="Verify installation/cache without starting a process"
    )
    args = parser.parse_args()
    local = Path(os.environ["LOCALAPPDATA"]) / "K8sHub"
    runtime = local / "prompt-guard-runtime"
    python = local / "prompt-guard-env/Scripts/python.exe"
    weight = (
        runtime
        / "models/hub/models--meta-llama--Llama-Prompt-Guard-2-86M/snapshots"
        / REVISION
        / "model.safetensors"
    )
    if not python.is_file() or not weight.is_file():
        raise RuntimeError(
            "Guard environment or pinned weights missing; follow docs/security/prompt-guard-live.txt"
        )
    if (runtime / ".env").exists():
        raise RuntimeError("Guard runtime must not contain a backend .env file")
    with weight.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != WEIGHT_SHA256:
        raise RuntimeError("Pinned model weight checksum mismatch; refusing to start")
    print("PASS: guard environment/cache present; pinned safetensors SHA-256 verified", flush=True)
    if args.check:
        return
    try:
        with socket.create_connection(("127.0.0.1", 8011), timeout=0.5):
            raise RuntimeError(
                "Port 8011 is already in use; inspect the running guard before starting another"
            )
    except OSError:
        pass
    allowed = (
        "PATH",
        "SYSTEMROOT",
        "WINDIR",
        "TEMP",
        "TMP",
        "LOCALAPPDATA",
        "APPDATA",
        "USERPROFILE",
    )
    env = {name: os.environ[name] for name in allowed if name in os.environ}
    env.update(
        {
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            "PYTHONUTF8": "1",
            "HF_HOME": str(runtime / "models"),
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "OMP_NUM_THREADS": "2",
            "MKL_NUM_THREADS": "2",
            "PROMPT_GUARD_MODEL_REVISION": REVISION,
        }
    )
    process = subprocess.Popen(
        [
            str(python),
            "-m",
            "uvicorn",
            "app.prompt_guard_main:app",
            "--host",
            "127.0.0.1",
            "--port",
            "8011",
        ],
        cwd=runtime,
        env=env,
    )
    try:
        raise SystemExit(process.wait())
    except KeyboardInterrupt:
        process.terminate()
        process.wait(timeout=10)
        raise SystemExit(130)


if __name__ == "__main__":
    main()
