import asyncio
import contextlib
from contextlib import asynccontextmanager

from dungeonbot_contracts.privacy import configure_private_logging
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.requests import ClientDisconnect

from .builtin_plugins import installed
from .chat import router as chat_router
from .config import Settings, settings
from .consent_checks import adopt_paper_lobbies
from .db import Database
from .exports import export_slots
from .gpu import GPUClient, worker_compatible
from .host_transport import HostBroker
from .lobby_events import lobby_watch_loop
from .lobby_events import router as lobby_events_router
from .local_hosts import router as local_host_router
from .personal import router as personal_router
from .plugins import mount
from .plugins import router as plugins_router
from .privacy import command_loop
from .realtime import router as websocket_router
from .request_audit import audit_request, configure_request_audit
from .retention import retention_loop
from .roster import Presence
from .roster import router as roster_router
from .routes import internal, router
from .seats import router as seats_router
from .security import RateLimiter
from .table import router as table_router
from .wake import WakeListener


def create_app(config: Settings | None = None, gpu=None, plugins=None):
    configure_private_logging()
    configure_request_audit()
    config = config or settings()
    plugins = plugins if plugins is not None else installed()

    @asynccontextmanager
    async def lifespan(app):
        from .erasure_journal import ErasureJournal
        from .restore_privacy import apply_journal, synchronize_journal

        journal = ErasureJournal(config.erasure_journal_dir, config.voice_encryption_key)
        async with app.state.db.sessions() as db:
            await synchronize_journal(db, journal)
            await apply_journal(db, journal)
            await adopt_paper_lobbies(db)
            await db.commit()
        task = asyncio.create_task(retention_loop(app))
        privacy_task = asyncio.create_task(command_loop(app))
        watch_task = asyncio.create_task(lobby_watch_loop(app))
        try:
            async with plugins.running(app):
                yield
        finally:
            task.cancel()
            privacy_task.cancel()
            watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watch_task
            with contextlib.suppress(asyncio.CancelledError):
                await task
            with contextlib.suppress(asyncio.CancelledError):
                await privacy_task
            await app.state.gpu.close()
            await app.state.hosts.close()
            await app.state.db.engine.dispose()

    app = FastAPI(title="DungeonBot", version="0.1.0", lifespan=lifespan)
    app.state.config = config
    app.state.plugins = plugins
    app.state.db = Database(config, plugins, app)
    app.state.gpu = gpu or GPUClient(config)
    app.state.hosts = HostBroker()
    app.state.limiter = RateLimiter()
    app.state.wake = WakeListener()
    app.state.audio_devices = set()
    app.state.audio_clients = {}  # device id -> "phone" | "pc", while its socket is open
    app.state.audio_holders = {}  # device id -> the socket streaming it
    app.state.parked_links = {}  # device id -> worker stream waiting for its phone to come back
    app.state.presence = Presence()
    app.state.audio_progress = {}  # session id -> device id -> session time of the last forwarded audio
    app.state.export_slots = export_slots()
    app.state.session_states = {}
    app.state.live_since = {}  # session id -> epoch ms of the last start/resume (capture floor for late audio)
    app.state.table_calibration = {}  # session id -> calibration round (memory only, mirrored in the ledger)
    app.state.table_locks = {}
    app.state.privacy_failure = None

    @app.middleware("http")
    async def perimeter(request: Request, call_next):
        # Both public auth mutations and authenticated requests require the configured origin.
        if request.url.path.startswith("/api/") and request.method not in {"GET", "HEAD", "OPTIONS"}:
            if request.headers.get("origin") != config.public_origin:
                return JSONResponse({"detail": "Origine interdite"}, status_code=403)
        if request.url.path.startswith("/api/") or request.url.path.startswith("/internal/"):
            size_header = request.headers.get("content-length", "0")
            if not size_header.isdigit() or int(size_header) > 2_000_000:
                return JSONResponse({"detail": "Requête trop volumineuse"}, status_code=413)
            # Also enforce the limit on chunked bodies with no Content-Length.
            chunks, total = [], 0
            try:
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > 2_000_000:
                        return JSONResponse({"detail": "Requête trop volumineuse"}, status_code=413)
                    chunks.append(chunk)
            except ClientDisconnect:
                # A mobile upload cut mid-way: nobody is left to read this answer, and it is not a fault.
                return JSONResponse({"detail": "Envoi interrompu"}, status_code=400)
            request._body = b"".join(chunks)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    app.middleware("http")(audit_request)

    @app.exception_handler(Exception)
    async def internal_error(request: Request, error: Exception):
        request_id = getattr(request.state, "request_id", "unavailable")
        return JSONResponse({"detail": "Erreur interne ; transmettez la référence à l’opérateur", "request_id": request_id},
                            status_code=500, headers={"X-Request-ID": request_id, "Cache-Control": "no-store"})

    app.include_router(local_host_router)
    app.include_router(plugins_router)
    app.include_router(router)
    app.include_router(personal_router)
    app.include_router(table_router)
    app.include_router(seats_router)
    app.include_router(roster_router)
    app.include_router(chat_router)
    app.include_router(lobby_events_router)
    app.include_router(internal)
    app.include_router(websocket_router)

    @app.get("/health/live")
    @app.get("/api/v1/health/live")
    async def live():
        return {"live": True, "mode": config.app_mode}

    @app.get("/health/ready")
    @app.get("/api/v1/health/ready")
    async def ready():
        try:
            async with app.state.db.sessions() as db:
                await db.execute(text("SELECT 1"))
            db_ready = True
        except Exception:
            db_ready = False
        health = await app.state.gpu.health() if config.server_worker_enabled else {"ready": False}
        gpu_ready = health.get("ready", False) and worker_compatible(config, health.get("mode"))
        okay = db_ready and (gpu_ready or not config.server_worker_enabled)
        return JSONResponse(
            {"ready": okay, "database": db_ready, "gpu": gpu_ready, "mode": config.app_mode},
            status_code=200 if okay else 503,
        )

    mount(app, plugins)
    return app


def app_factory():
    return create_app()
