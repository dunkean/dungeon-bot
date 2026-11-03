import argparse
import asyncio
import json
import os
import secrets
import socket
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import uvicorn
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from .bridge import Bridge


def pairing_destination(value, *, demo=False, allow_loopback_site=False):
    parsed = urlsplit(value)
    if parsed.username or parsed.password or parsed.query or parsed.path != "/host-pair":
        raise ValueError("Lien d’appairage invalide")
    if not parsed.hostname or len(parsed.fragment) < 40 or len(parsed.fragment) > 100:
        raise ValueError("Code d’appairage absent")
    if parsed.scheme != "https" and not ((demo or allow_loopback_site) and parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1"}):
        raise ValueError("Le site doit utiliser HTTPS (HTTP localhost uniquement en démo)")
    return f"{parsed.scheme}://{parsed.netloc}", parsed.fragment


class PairInput(BaseModel):
    pairing_url: str = Field(max_length=2048)


def private_state(root, state_dir=None):
    directory = state_dir or root / "data" / "local-host"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / "worker.json"
    if not path.exists():
        path.write_text(json.dumps({"secret": secrets.token_urlsafe(32), "key": Fernet.generate_key().decode()}))
        path.chmod(0o600)
    return directory, json.loads(path.read_text())


def discard_crash_spool(directory):
    # Credentials are never persisted. Old events must not deadlock readiness
    # or be associated with the next paired lobby after a process crash.
    spool = directory / "events"
    for pattern in ("*.event", "*.tmp"):
        for path in spool.glob(pattern):
            if path.is_file():
                path.unlink()


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def worker_environment(root, directory, state, port, *, demo=False):
    env = os.environ.copy()
    env.update({
        "PYTHONPATH": os.pathsep.join(str(root / path) for path in ("services/gpu-worker", "packages/contracts", "services/text-processing")),
        "APP_MODE": "demo" if demo else "production", "SERVICE_SECRET": state["secret"],
        "WORKER_EVENT_KEY": state["key"], "EVENT_SPOOL_DIR": str(directory / "events"),
        "VM_URL": f"http://127.0.0.1:{port}", "VM_PRIVATE_TRANSPORT": "local_host",
        "REMOTE_LLM_ENABLED": "false", "LLM_PROVIDER": "disabled" if demo else "local",
        "TEXT_PROCESSING_MODE": "legacy",
        "ASR_BACKEND": "mock" if demo else "faster_whisper",
        "ASR_MODEL": "DEMO" if demo else "large-v3-turbo",
        "DIAR_BACKEND": "mock" if demo else "nemotron3",
        "EMBEDDING_BACKEND": "mock" if demo else "wespeaker_onnx",
        "EMBEDDING_ONNX_PATH": str(root / "models/ecapa.onnx"),
        "EMBEDDING_SHA256": "d71b85d9b48058ef68004f04f1b78acebefb9dfcf542e19b976a12a5ad1f10b0",
    })
    # Keep ASR/text endpoints on this PC, regardless of inherited worker settings.
    env.update({"LLM_BASE_URL": "http://127.0.0.1:11434/v1", "LLM_MODEL": "qwen3:4b",
                "VOXTRAL_URL": "ws://127.0.0.1:8000/v1/realtime", "QWEN_URL": "ws://127.0.0.1:8001/internal/realtime"})
    if not demo and cloud_text_enabled(env):
        # Live correction + in/out-of-game routing through Anthropic/OpenAI; no local LLM needed.
        env.update({"TEXT_PROCESSING_MODE": "cloud", "LLM_PROVIDER": "disabled"})
    table_environment(env, demo=demo)
    return env


def table_environment(env, *, demo=False):
    """Multi-phone table pipeline defaults; explicit TABLE_* / TRANSCRIBE_* values from the shell win.

    DUNGEONBOT_TABLE=off falls back to the legacy per-phone pipeline (the lobby can also choose
    "legacy" live from its tuning). Demo mode uses the deterministic mock Whisper and keeps the
    legacy pipeline by default unless DUNGEONBOT_TABLE=on (a lobby tuning can still pick "table").
    """
    choice = env.get("DUNGEONBOT_TABLE", "").strip().lower()
    enabled = choice not in {"off", "0", "false", "legacy"}
    default_table = enabled and (choice in {"on", "1", "true", "table"} or not demo)
    env.setdefault("TABLE_ENABLED", "true" if enabled else "false")
    env.setdefault("TABLE_DEFAULT_PIPELINE", "table" if default_table else "legacy")
    env.setdefault("TABLE_ASR_MODEL", "large-v3-turbo")
    env.setdefault("TABLE_ASR_COMPUTE_TYPE", "float16")
    env.setdefault("TABLE_ASR_CONCURRENCY", "1" if demo else "2")
    env.setdefault("TABLE_ASR_DEVICE", "cpu" if demo else "cuda")
    env.setdefault("TRANSCRIBE_MAX_SECONDS", "30")
    # Durable session archive on this PC (audio + raw/curated transcripts + decisions); the lobby can
    # switch it off. DUNGEONBOT_ARCHIVE=off disables it entirely.
    if env.get("DUNGEONBOT_ARCHIVE", "").strip().lower() not in {"off", "0", "false"} and not demo:
        env.setdefault("TABLE_ARCHIVE_DIR", str(Path.home() / "dungeonbot-archive"))
    return env


def cloud_text_enabled(env=None):
    env = env if env is not None else os.environ
    if env.get("DUNGEONBOT_TEXT_LLM", "cloud").lower() == "local":
        return False
    return bool(env.get("ANTHROPIC_API_KEY") or env.get("OPENAI_API_KEY"))


def create_app(bridge, *, root=None, port=8095, launch_worker=False, llm_url="http://127.0.0.1:11434/v1", llm_model="qwen3:4b", state_dir=None, allow_loopback_site=False):
    origin = f"http://127.0.0.1:{port}"
    csrf = secrets.token_urlsafe(32)
    process = None
    log = None
    llm_process = None

    @asynccontextmanager
    async def lifespan(app):
        nonlocal process, log, llm_process
        if launch_worker:
            directory, state = private_state(root, state_dir)
            discard_crash_spool(directory)
            python = root / (".venv/bin/python" if bridge.demo else "services/gpu-worker/.venv/bin/python")
            if not python.exists():
                raise RuntimeError("Installez les dépendances avec scripts/install_local_host.sh")
            log_path = directory / "worker.log"
            log = log_path.open("w")
            log_path.chmod(0o600)
            ollama = root / "data/local-host/runtime/bin/ollama"
            if not bridge.demo and not cloud_text_enabled() and llm_url == "http://127.0.0.1:11434/v1" and ollama.exists():
                async with httpx.AsyncClient(trust_env=False) as http:
                    try:
                        await http.get("http://127.0.0.1:11434/api/version", timeout=2)
                    except httpx.HTTPError:
                        llm_process = await asyncio.create_subprocess_exec(str(ollama), "serve", cwd=root,
                            env={**os.environ, "OLLAMA_HOST": "127.0.0.1:11434", "OLLAMA_NO_CLOUD": "1",
                                 "OLLAMA_MODELS": str(directory / "ollama-models")}, stdout=log, stderr=log)
            env = worker_environment(root, directory, state, port, demo=bridge.demo)
            if not cloud_text_enabled(env):
                env.update({"LLM_BASE_URL": llm_url, "LLM_MODEL": llm_model})
            cuda_libs = list((root / "services/gpu-worker/.venv/lib").glob("python*/site-packages/nvidia/*/lib"))
            if cuda_libs:
                env["LD_LIBRARY_PATH"] = os.pathsep.join([*(str(path) for path in cuda_libs), env.get("LD_LIBRARY_PATH", "")])
            process = await asyncio.create_subprocess_exec(
                str(python), "-m", "uvicorn", "dungeonbot_worker.main:app_factory", "--factory",
                "--host", "127.0.0.1", "--port", str(urlsplit(bridge.worker_url).port), "--no-access-log",
                cwd=root, env=env,
                stdout=log, stderr=log,
            )
        try:
            yield
        finally:
            await bridge.close()
            if process and process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 10)
                except TimeoutError:
                    process.kill()
                    await process.wait()
            if log:
                log.close()
            if llm_process and llm_process.returncode is None:
                llm_process.terminate()
                try:
                    await asyncio.wait_for(llm_process.wait(), 10)
                except TimeoutError:
                    llm_process.kill()
                    await llm_process.wait()

    app = FastAPI(title="DungeonBot Hôte", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def local_perimeter(request: Request, call_next):
        if request.headers.get("host") != f"127.0.0.1:{port}":
            return JSONResponse({"detail": "Adresse locale requise"}, status_code=403)
        if request.method == "POST" and not request.url.path.startswith("/internal/"):
            if request.headers.get("origin") != origin or not secrets.compare_digest(request.headers.get("x-host-csrf", ""), csrf):
                return JSONResponse({"detail": "Origine locale requise"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        return response

    @app.get("/", response_class=HTMLResponse)
    async def dashboard():
        return (Path(__file__).with_name("dashboard.html")).read_text(encoding="utf-8")

    @app.get("/status")
    async def status():
        health = await bridge.health()
        return {"health": health, "connection": bridge.status, "site": bridge.site,
                "session_id": bridge.session_id, "connected": bridge.socket is not None,
                "csrf": csrf, "worker_running": process.returncode is None if process else None}

    @app.post("/pair")
    async def pair(data: PairInput):
        if bridge.task:
            if not bridge.task.done():
                raise HTTPException(409, "Déconnectez le lobby actuel avant un nouvel appairage")
            await bridge.stop()
        if not (await bridge.health()).get("ready"):
            raise HTTPException(409, "Validez d’abord la pile IA locale")
        try:
            site, token = pairing_destination(data.pairing_url, demo=bridge.demo, allow_loopback_site=allow_loopback_site)
            async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as http:
                response = await http.post(site + "/api/v1/local-host/claim", json={"pairing_token": token}, headers={"Origin": site})
                response.raise_for_status()
                claim = response.json()
        except (ValueError, httpx.HTTPError):
            raise HTTPException(400, "Appairage refusé : vérifiez le lien, sa validité et le certificat du site") from None
        bridge.site, bridge.credential, bridge.session_id = site, claim["credential"], claim["session_id"]
        bridge.status = "Connexion au lobby"
        bridge.task = asyncio.create_task(bridge.connect())
        return {"session_url": site + "/sessions/" + bridge.session_id}

    @app.post("/disconnect")
    async def disconnect():
        await bridge.stop()
        bridge.credential = None
        return {"disconnected": True}

    @app.post("/internal/worker-events")
    async def events(request: Request):
        if not secrets.compare_digest(request.headers.get("authorization", ""), bridge.headers["Authorization"]):
            raise HTTPException(401, "Worker local requis")
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 2_000_000:
                raise HTTPException(413, "Événement trop volumineux")
        try:
            return await bridge.event(json.loads(raw))
        except (ValueError, httpx.HTTPError, TimeoutError):
            raise HTTPException(503, "Site indisponible : événement non acquitté") from None

    return app


def main():
    parser = argparse.ArgumentParser(description="DungeonBot Hôte — calcul IA sur ce PC")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[3])
    parser.add_argument("--port", type=int, default=8095)
    parser.add_argument("--demo", action="store_true", help="Démonstration explicite sans modèles réels")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--llm-url", default="http://127.0.0.1:11434/v1")
    parser.add_argument("--llm-model", default="qwen3:4b")
    parser.add_argument("--state-dir", type=Path, help="Répertoire privé indépendant (tests / plusieurs instances)")
    parser.add_argument("--allow-loopback-site", action="store_true", help="Autoriser un site HTTP localhost pour le prototype local")
    args = parser.parse_args()
    root = args.root.resolve()
    parsed_llm = urlsplit(args.llm_url)
    if parsed_llm.hostname != "127.0.0.1" or parsed_llm.scheme != "http" or parsed_llm.username or parsed_llm.password:
        parser.error("--llm-url doit rester sur http://127.0.0.1")
    state_dir = args.state_dir.resolve() if args.state_dir else None
    _, state = private_state(root, state_dir)
    worker_port = free_port()
    bridge = Bridge(f"http://127.0.0.1:{worker_port}", state["secret"], demo=args.demo)
    if not args.no_browser:
        webbrowser.open(f"http://127.0.0.1:{args.port}")
    uvicorn.run(create_app(bridge, root=root, port=args.port, launch_worker=True, llm_url=args.llm_url, llm_model=args.llm_model, state_dir=state_dir, allow_loopback_site=args.allow_loopback_site), host="127.0.0.1", port=args.port,
                access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
