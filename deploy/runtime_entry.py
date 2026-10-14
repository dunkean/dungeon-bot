"""Container bootstrap; read file secrets without putting them in argv/config output."""
import argparse
import os
import site
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def load_secrets():
    for name in ("SERVICE_SECRET", "VOICE_ENCRYPTION_KEY", "WORKER_EVENT_KEY", "VOXTRAL_API_KEY", "LLM_API_KEY"):
        if path := os.environ.get(name + "_FILE"):
            value = Path(path).read_text().strip()
            if not value:
                raise ValueError("Empty secret file")
            os.environ[name] = value
    if path := os.environ.get("DB_PASSWORD_FILE"):
        password = Path(path).read_text().strip()
        user, database = os.getenv("DB_USER", "dungeonbot"), os.getenv("DB_NAME", "dungeonbot")
        host, port = os.getenv("DB_HOST", "postgres"), int(os.getenv("DB_PORT", "5432"))
        if not password or any(character in host for character in "/@?#"):
            raise ValueError("Invalid database configuration")
        os.environ["DATABASE_URL"] = f"postgresql+asyncpg://{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(password, safe='')}@{host}:{port}/{urllib.parse.quote(database, safe='')}"


def healthy(url, private=False):
    headers = {"Authorization": "Bearer " + os.environ["SERVICE_SECRET"]} if private else {}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=3) as response:
            return response.status == 200
    except (urllib.error.URLError, TimeoutError):
        return False


def wait_for_asr():
    backend = os.getenv("ASR_BACKEND", "voxtral_realtime")
    if backend in {"mock", "faster_whisper"}:
        return
    url = "http://qwen:8001/health/ready" if backend == "qwen3_asr" else "http://voxtral:8000/health"
    deadline = time.monotonic() + int(os.getenv("MODEL_STARTUP_SECONDS", "900"))
    while not healthy(url, private=True):
        if time.monotonic() >= deadline:
            raise RuntimeError("Requested ASR did not become ready")
        time.sleep(1)


def arguments(values):
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=["api", "worker", "voxtral", "llm", "qwen", "exec"])
    parser.add_argument("--health", action="store_true")
    if values and values[0] == "exec":
        result = argparse.Namespace(role="exec", health=False, execution=values[1:])
        if not result.execution:
            parser.error("exec requires a command")
    else:
        result = parser.parse_args(values)
        result.execution = []
    return result


def main(role, health=False, execution=()):
    load_secrets()
    if health:
        url = {"api": "http://127.0.0.1:8090/health/live", "worker": "http://127.0.0.1:8091/health/ready",
               "voxtral": "http://127.0.0.1:8000/health", "llm": "http://127.0.0.1:8002/health", "qwen": "http://127.0.0.1:8001/health/ready"}[role]
        return 0 if healthy(url, private=role in {"worker", "qwen"}) else 1
    libraries = [str(path) for folder in site.getsitepackages() for path in (Path(folder) / "nvidia").glob("*/lib")]
    if libraries:
        os.environ["LD_LIBRARY_PATH"] = ":".join([*libraries, os.environ.get("LD_LIBRARY_PATH", "")])
    if role == "exec":
        os.execvp(execution[0], execution)
    if role == "api":
        subprocess.run(["alembic", "-c", "apps/api/alembic.ini", "upgrade", "head"], check=True)
        command = ["uvicorn", "dungeonbot.main:app_factory", "--factory", "--host", "0.0.0.0", "--port", "8090", "--no-access-log"]
    elif role == "worker":
        if os.getenv("EMBEDDING_BACKEND", "wespeaker_onnx") == "wespeaker_onnx":
            if not Path(os.getenv("EMBEDDING_ONNX_PATH", "models/ecapa.onnx")).exists():
                subprocess.run([sys.executable, "scripts/prepare_voice_model.py"], check=True)
        wait_for_asr()
        command = ["uvicorn", "dungeonbot_worker.main:app_factory", "--factory", "--host", "0.0.0.0", "--port", "8091", "--no-access-log"]
    elif role == "qwen":
        command = ["uvicorn", "server:app", "--app-dir", "services/qwen-asr", "--host", "0.0.0.0", "--port", "8001", "--no-access-log"]
    else:
        os.environ["VLLM_API_KEY"] = os.environ["SERVICE_SECRET"]
        model = os.getenv("ASR_MODEL", "mistralai/Voxtral-Mini-4B-Realtime-2602") if role == "voxtral" else os.environ["LLM_MODEL"]
        fraction = float(os.getenv("MODEL_GPU_MEMORY_UTILIZATION", "0.45"))
        length = int(os.getenv("MODEL_MAX_LEN", "4096"))
        sequences = int(os.getenv("MODEL_MAX_SEQS", "12" if role == "voxtral" else "2"))
        if not 0.05 <= fraction <= 0.9 or not 512 <= length <= 65536 or not 1 <= sequences <= 12:
            raise ValueError("Invalid model resource limit")
        command = ["vllm", "serve", model, "--host", "0.0.0.0", "--port", "8000" if role == "voxtral" else "8002",
                   "--gpu-memory-utilization", str(fraction), "--max-model-len", str(length), "--max-num-seqs", str(sequences),
                   "--enforce-eager", "--no-enable-log-requests", "--no-enable-log-outputs"]
    os.execvp(command[0], command)


if __name__ == "__main__":
    args = arguments(sys.argv[1:])
    try:
        raise SystemExit(main(args.role, args.health, args.execution))
    except Exception as error:
        print("Container startup failed: " + type(error).__name__, file=sys.stderr)
        raise SystemExit(1) from None
