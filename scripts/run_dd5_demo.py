"""Isolated D&D 5e demonstrator; --verify runs the full browser/audio/knowledge flow."""
import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
from cryptography.fernet import Fernet


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--real", action="store_true", help="Real local CUDA/ASR/diarization/LLM, no mock adapters")
    parser.add_argument("--wav", type=Path)
    parser.add_argument("--synthetic", action="store_true", help="The provided WAV is generated speech, never a human recording")
    parser.add_argument("--llm-url", default="http://127.0.0.1:11434/v1")
    parser.add_argument("--llm-model", default="qwen3:4b")
    args = parser.parse_args()
    if args.real and args.verify and (not args.wav or not args.synthetic):
        parser.error("Real verification requires --wav and --synthetic")
    root = Path(__file__).resolve().parents[1]
    directory = root / "data/dd5-demo" / ("real" if args.real else "demo")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_path = directory / "server.json"
    if not state_path.exists():
        state_path.write_text(json.dumps({"service_secret": os.urandom(32).hex(), "key": Fernet.generate_key().decode()}))
        state_path.chmod(0o600)
    state = json.loads(state_path.read_text())
    api_url, web_url, host_url = "http://127.0.0.1:8297", "http://localhost:5285", "http://127.0.0.1:8296"
    env = {**os.environ, "PYTHONPATH": ":".join(str(root / p) for p in ("apps/api", "packages/contracts", "packages/knowledge", "services/gpu-worker", "services/local-host")),
        "APP_MODE": "test" if args.real else "demo", "PUBLIC_ORIGIN": web_url, "COOKIE_SECURE": "false",
        "DATABASE_URL": f"sqlite+aiosqlite:///{directory}/site.db", "SERVER_WORKER_ENABLED": "false",
        "GPU_PRIVATE_TRANSPORT": "loopback", "GPU_URL": "http://127.0.0.1:1", "SERVICE_SECRET": state["service_secret"],
        "VOICE_ENCRYPTION_KEY": state["key"], "ERASURE_JOURNAL_DIR": str(directory / "erasure"),
        "DEMO_TRANSCRIPT": "Comment fonctionne la concentration ?", "ASR_LANGUAGE": "auto",
        "DUNGEONBOT_API_URL": api_url, "DUNGEONBOT_TEST_URL": web_url, "DUNGEONBOT_HOST_TEST_URL": host_url,
        "DUNGEONBOT_DD5_REAL": "1" if args.real else "0", "DUNGEONBOT_DD5_OUTPUT": str(directory)}
    if args.wav:
        env.update({"DUNGEONBOT_TEST_WAV": str(args.wav.resolve()), "DUNGEONBOT_TEST_AUDIO_SOURCE": "synthetic"})
    python = str(root / ".venv/bin/python")
    subprocess.run([python, "-m", "alembic", "-c", "apps/api/alembic.ini", "upgrade", "head"], cwd=root, env=env, check=True)
    host_command = [python, "-m", "dungeonbot_host.main", "--port", "8296", "--no-browser", "--state-dir", str(directory / "host"),
                    "--llm-url", args.llm_url, "--llm-model", args.llm_model, "--allow-loopback-site"]
    if not args.real:
        host_command.append("--demo")
    processes = []
    try:
        for number, (command, cwd) in enumerate([
            ([python, "-m", "uvicorn", "dungeonbot.main:app_factory", "--factory", "--host", "127.0.0.1", "--port", "8297", "--no-access-log"], root),
            (host_command, root), (["npm", "run", "dev", "--", "--port", "5285"], root / "apps/web"),
        ]):
            log_path = directory / f"service-{number}.log"
            log = log_path.open("w")
            log_path.chmod(0o600)
            process = subprocess.Popen(command, cwd=cwd, env=env, stdout=log, stderr=log, start_new_session=True)
            processes.append((process, log))
        for url in (api_url + "/health/live", web_url, host_url + "/status"):
            for _ in range(120):
                try:
                    if httpx.get(url, timeout=2, trust_env=False).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                if any(process.poll() is not None for process, _ in processes):
                    raise RuntimeError("A demo service exited; inspect private service logs")
                time.sleep(0.5)
            else:
                raise RuntimeError("A demo service did not start")
        print(f"D&D 5e demonstrator: {web_url} | Local host: {host_url}", flush=True)
        if args.verify:
            return subprocess.run(["npx", "playwright", "test", "e2e/dd5-demo.spec.ts"], cwd=root / "apps/web", env=env).returncode
        while all(process.poll() is None for process, _ in processes):
            time.sleep(1)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        for process, _ in processes:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
        for process, log in processes:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            log.close()


if __name__ == "__main__":
    sys.exit(main())
