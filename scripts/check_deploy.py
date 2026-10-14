#!/usr/bin/env python3
"""Inspect rendered Compose security boundaries; print no environment values."""
import argparse
import ipaddress
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def configuration(root, stack, compose, demo):
    folder = root / "deploy" / stack
    command = [compose, "--project-directory", str(folder), "--env-file", str(folder / ".env"), "-f", str(ROOT / "deploy" / stack / "compose.yaml")]
    if demo:
        command.extend(["-f", str(ROOT / "deploy" / stack / "compose.demo.yaml")])
    command.extend(["config", "--format", "json"])
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode:
        raise ValueError("Compose configuration rejected; check required fields/files")
    return json.loads(result.stdout)


def check(vm, gpu, demo):
    mode = "demo" if demo else "production"
    assert vm["services"]["api"]["environment"]["APP_MODE"] == mode
    assert gpu["services"]["worker"]["environment"]["APP_MODE"] == mode
    for stack, proxy in [(vm, "caddy"), (gpu, "proxy")]:
        listener = stack["services"][proxy]
        listener_uid = int(listener["user"].split(":")[0])
        for secret in listener["secrets"]:
            path = Path(stack["secrets"][secret["source"]]["file"])
            assert path.stat().st_uid == listener_uid, "TLS proxy must own its private certificate/key mounts"
        for volume in listener.get("volumes", []):
            if volume["target"] in {"/data", "/config"}:
                path = Path(volume["source"])
                assert path.is_dir() and path.stat().st_uid == listener_uid and path.stat().st_mode & 0o200, "TLS proxy requires writable state owned by its configured UID"
        for name, service in stack["services"].items():
            if name != proxy:
                assert not service.get("ports"), "Only the TLS proxy may publish host ports"
        for secret in stack["secrets"].values():
            path = Path(secret["file"])
            assert path.is_file() and not path.stat().st_mode & 0o077, "Missing or non-private secret file"
        for name in (["api"] if stack is vm else ["worker", "voxtral", "llm", "qwen"]):
            if name not in stack["services"]:
                continue
            env = stack["services"][name].get("environment", {})
            assert all(not env.get(key) for key in ["SERVICE_SECRET", "VOICE_ENCRYPTION_KEY", "WORKER_EVENT_KEY", "DATABASE_URL", "LLM_API_KEY", "VLLM_API_KEY"]), "Use file secrets rather than plain Compose environment secrets"
        for port in stack["services"][proxy]["ports"]:
            if int(port["target"]) == 8443:
                address = ipaddress.ip_address(port["host_ip"])
                assert address.is_private and not address.is_unspecified, "Private port must bind a specific private IP"
    assert not vm["services"]["api"].get("deploy", {}).get("resources", {}).get("reservations", {}).get("devices")
    worker = gpu["services"]["worker"]
    env = worker["environment"]
    assert env["VM_PRIVATE_TRANSPORT"] == "tls" and env["VM_URL"].startswith("https://")
    assert vm["services"]["api"]["environment"]["GPU_PRIVATE_TRANSPORT"] == "tls"
    assert str(env["REMOTE_LLM_ENABLED"]).lower() == "false"
    devices = worker.get("deploy", {}).get("resources", {}).get("reservations", {}).get("devices", [])
    if demo:
        assert not devices and all(env[key] == "mock" for key in ["ASR_BACKEND", "DIAR_BACKEND", "EMBEDDING_BACKEND"])
    else:
        assert devices and all(env[key] != "mock" for key in ["ASR_BACKEND", "DIAR_BACKEND", "EMBEDDING_BACKEND"])
        backend = env["ASR_BACKEND"]
        expected = "voxtral" if backend == "voxtral_realtime" else "qwen" if backend == "qwen3_asr" else None
        if expected:
            assert expected in gpu["services"], "Enable the selected ASR Compose profile"
        for name in {"voxtral", "qwen"} - {expected}:
            assert name not in gpu["services"], "Select one ASR runtime profile"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compose", default="docker-compose")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--demo", action="store_true")
    args = parser.parse_args()
    check(configuration(args.root, "vm", args.compose, args.demo), configuration(args.root, "gpu", args.compose, args.demo), args.demo)
    print("Independent VM/GPU Compose boundaries verified (" + ("demo" if args.demo else "production") + ")")
