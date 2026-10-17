"""Run the local-host browser flow on isolated SQLite/services, no existing stack changes."""
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from cryptography.fernet import Fernet

root = Path(__file__).resolve().parents[1]
python = root / ".venv/bin/python"
api_url, web_url, host_url = "http://127.0.0.1:8197", "http://localhost:5185", "http://127.0.0.1:8196"
env = {**os.environ, "PYTHONPATH": ":".join(str(root / p) for p in ("apps/api", "packages/contracts", "packages/knowledge", "services/gpu-worker", "services/local-host")),
       "APP_MODE": "demo", "COOKIE_SECURE": "false", "PUBLIC_ORIGIN": web_url,
       "SERVICE_SECRET": "isolated-host-e2e-" + os.urandom(24).hex(), "VOICE_ENCRYPTION_KEY": Fernet.generate_key().decode(),
       "SERVER_WORKER_ENABLED": "false", "GPU_PRIVATE_TRANSPORT": "loopback", "GPU_URL": "http://127.0.0.1:1",
       "DUNGEONBOT_API_URL": api_url, "DUNGEONBOT_TEST_URL": web_url, "DUNGEONBOT_HOST_TEST_URL": host_url}
processes = []
with tempfile.TemporaryDirectory(prefix="dungeonbot-host-e2e-") as temp:
    directory = Path(temp)
    env.update({"DATABASE_URL": f"sqlite+aiosqlite:///{directory}/test.db", "ERASURE_JOURNAL_DIR": str(directory / "erasure")})
    subprocess.run([str(python), "-m", "alembic", "-c", "apps/api/alembic.ini", "upgrade", "head"], cwd=root, env=env, check=True)
    try:
        commands = [
            ([str(python), "-m", "uvicorn", "dungeonbot.main:app_factory", "--factory", "--host", "127.0.0.1", "--port", "8197", "--no-access-log"], root),
            ([str(python), "-m", "dungeonbot_host.main", "--demo", "--no-browser", "--port", "8196", "--state-dir", str(directory / "host")], root),
            (["npm", "run", "dev", "--", "--port", "5185"], root / "apps/web"),
        ]
        for index, (command, cwd) in enumerate(commands):
            log = (directory / f"service-{index}.log").open("w+")
            process = subprocess.Popen(command, cwd=cwd, env=env, stdout=log, stderr=log, start_new_session=True)
            processes.append((process, log))
        for url in (api_url + "/health/live", host_url + "/status", web_url):
            for _ in range(60):
                try:
                    response = httpx.get(url, timeout=2, trust_env=False)
                    if response.status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                if any(process.poll() is not None for process, _ in processes):
                    raise RuntimeError("An isolated E2E service exited")
                time.sleep(0.5)
            else:
                raise RuntimeError("Isolated E2E service not ready")
        result = subprocess.run(["npx", "playwright", "test", "e2e/local-host.spec.ts", "e2e/lobby-roles.spec.ts"], cwd=root / "apps/web", env=env)
        if result.returncode:
            for _, log in processes:
                log.flush()
                log.seek(0)
                print(log.read()[-4000:])
        sys.exit(result.returncode)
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
