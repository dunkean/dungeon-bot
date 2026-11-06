import asyncio
import base64
import binascii
import contextlib
import logging
import secrets
from contextlib import asynccontextmanager
from typing import Any, Literal
from uuid import UUID

import httpx
from dungeonbot_contracts.knowledge import KnowledgeRequest
from dungeonbot_contracts.privacy import configure_private_logging
from dungeonbot_contracts.telemetry import process_metrics
from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .adapters.asr import MockBackend, QwenBackend, VoxtralBackend, WhisperBackend
from .adapters.diarization import MockDiarBackend, NemotronBackend
from .adapters.voice import MockEmbedding, MockVAD, SileroBackend, TitaNetEmbedding, WeSpeakerONNX
from .assistant import AssistantInput, assist
from .classification import Classifier
from .config import WorkerSettings
from .events import EventDelivery
from .knowledge import answer_knowledge
from .pipeline import SessionPipeline, enroll, probe_voice


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    person_id: UUID
    model_id: str = Field(max_length=200)
    embeddings: list[list[float]] = Field(max_length=20)


class VoiceProbe(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pcm: str = Field(max_length=426668)
    candidate: Candidate


class Hello(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["hello"]
    schema_version: Literal[1]
    session_id: UUID
    stream_id: UUID
    generation: str = Field(min_length=10, max_length=100)
    candidates: list[Candidate] = Field(max_length=100)
    anchor_ms: float = Field(ge=0)
    anchor_sample: int = Field(ge=0)
    alignment_uncertainty_ms: float = Field(ge=0, le=250)
    sample_period_ms: float = Field(1 / 16, ge=0.9995 / 16, le=1.0005 / 16)
    remote_llm_opt_in: bool = False
    dictionary: list[str] = Field(default_factory=list, max_length=100)
    roster: list[dict[str, str | None]] = Field(default_factory=list, max_length=60)
    # Owner of the phone: reviewable fallback attribution only when no voiceprint matches.
    owner_person_id: UUID | None = None
    mode: Literal["production", "demo", "test"]
    # Lobby TableTuning (dungeonbot_contracts.table_tuning); unknown keys ignored. The first hello
    # of a session picks the pipeline from tuning.pipeline_mode ("table" | "legacy").
    tuning: dict[str, Any] = Field(default_factory=dict, max_length=200)
    # GM lobby context (campaign, characters, places, previous sessions) for the curation prompt.
    game_context: str = Field("", max_length=9000)


class Control(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["stop", "revoke_person", "erase", "refresh_person", "detach", "tuning", "calibration", "context"]
    session_id: UUID | None = None
    person_id: UUID | None = None
    person_ids: list[UUID] = Field(default_factory=list, max_length=1000)
    stream_ids: list[UUID] = Field(default_factory=list, max_length=1000)
    session_ids: list[UUID] = Field(default_factory=list, max_length=1000)
    candidate: Candidate | None = None
    tuning: dict[str, Any] | None = Field(None, max_length=200)
    calibration: dict[str, Any] | None = Field(None, max_length=20)
    context: str | None = Field(None, max_length=9000)


class TableStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: UUID
    trace: bool = False


class TranscribeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: UUID | None = None
    # base64 PCM16 LE mono 16 kHz; 60 s ceiling here, the configured limit is checked after decoding.
    pcm: str = Field(max_length=2_560_008)


def table_backend_factory(config):
    """(model, compute_type, concurrency) -> Whisper backend of the shared table ASR scheduler."""
    from .adapters.whisper_table import MockTableASR, TableWhisper

    language = None if config.asr_language == "auto" else config.asr_language
    if config.asr_backend == "mock":
        text = config.demo_transcript and "[DÉMO] " + config.demo_transcript
        return lambda model, compute_type, concurrency: MockTableASR(
            model, compute_type, concurrency, language, text=text or "[DÉMO] Je tente de crocheter la serrure.")
    return lambda model, compute_type, concurrency: TableWhisper(
        model, compute_type, concurrency, language, device=config.table_asr_device)


async def start_table_scheduler(config):
    from .table.scheduler import ASRScheduler

    scheduler = ASRScheduler(
        table_backend_factory(config), model=config.table_asr_model, compute_type=config.table_asr_compute_type,
        concurrency=config.table_asr_concurrency, language=None if config.asr_language == "auto" else config.asr_language,
    )
    await scheduler.start()
    return scheduler


async def authenticate(request: Request):
    expected = "Bearer " + request.app.state.config.service_secret
    if not request.app.state.config.service_secret or not secrets.compare_digest(
        request.headers.get("authorization", ""), expected
    ):
        raise HTTPException(401, "Authentification de service requise")


def load_adapters(config):
    if config.app_mode in {"demo", "test"} and config.asr_backend == "mock":
        asr = MockBackend(config.demo_transcript)
    else:
        asr = {
            "voxtral_realtime": VoxtralBackend,
            "qwen3_asr": QwenBackend,
            "faster_whisper": WhisperBackend,
        }[config.asr_backend](config)
    diar = MockDiarBackend() if config.diar_backend == "mock" else NemotronBackend(config)
    embedding = {
        "wespeaker_onnx": WeSpeakerONNX,
        "titanet": TitaNetEmbedding,
        "mock": lambda _: MockEmbedding(),
    }[config.embedding_backend](config)
    vad_factory = (
        (lambda: MockVAD())
        if config.app_mode in {"demo", "test"} and config.diar_backend == "mock"
        else SileroBackend().open
    )
    # Real VAD warmup is required before declaring readiness.
    import numpy as np

    vad_factory().probability(np.zeros(1024, dtype=np.float32))
    return asr, diar, embedding, vad_factory


def create_app(config=None):
    configure_private_logging()
    config = config or WorkerSettings()

    @asynccontextmanager
    async def lifespan(app):
        delivery = EventDelivery(config)
        app.state.delivery = delivery
        await delivery.start()
        try:
            asr, diar, embedding, vad_factory = await asyncio.to_thread(load_adapters, config)
            await asr.warmup()
            classifier = Classifier(config)
            await classifier.probe()
            if config.table_enabled:
                # One Whisper for every table session; the legacy per-phone ASR stays loaded as fallback.
                try:
                    app.state.scheduler = await start_table_scheduler(config)
                except Exception as error:  # legacy pipeline keeps working; health reports the table failure
                    app.state.table_failure = f"{type(error).__name__}: {str(error)[:300]}"
                    logging.getLogger(__name__).warning("Table ASR scheduler unavailable: %s", type(error).__name__)
            app.state.engine = SessionPipeline(
                config, asr, diar, embedding, vad_factory, classifier, delivery, scheduler=app.state.scheduler
            )
            app.state.models = {
                "asr": asr.model_id,
                "diarization": diar.model_id,
                "embedding": embedding.model_id,
                "vad": "DEMO-energy" if config.diar_backend == "mock" else "Silero-VAD",
                **({"table_asr": app.state.scheduler.model_id} if app.state.scheduler else {}),
            }
            if config.vm_private_transport == "local_host" and config.app_mode == "production":
                import torch

                app.state.hardware = {
                    "cuda_available": torch.cuda.is_available(),
                    "devices": [{"name": torch.cuda.get_device_name(i),
                                 "total_memory_mb": torch.cuda.get_device_properties(i).total_memory // 2**20}
                                for i in range(torch.cuda.device_count())],
                }
                if not app.state.hardware["cuda_available"]:
                    raise RuntimeError("CUDA indisponible pour l’hôte local")
            app.state.ready = True
        except Exception as error:
            # Keep diagnostics reachable. Do not silently replace missing real models with mocks.
            app.state.ready = False
            app.state.failure = type(error).__name__
            app.state.failure_detail = str(error)[:500]

        async def cleanup_audio():
            while True:
                await asyncio.sleep(1)
                if app.state.engine:
                    app.state.engine.prune()

        cleanup_task = asyncio.create_task(cleanup_audio())
        yield
        cleanup_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cleanup_task
        app.state.ready = False
        if app.state.engine:
            for stream in list(app.state.engine.streams.values()):
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(stream.finish(), 10)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(app.state.engine.close_tables(), 15)
            for task in list(app.state.engine.tasks):
                task.cancel()
            await app.state.engine.classifier.close()
        if app.state.scheduler:
            with contextlib.suppress(Exception):
                await app.state.scheduler.close()
        with contextlib.suppress(TimeoutError):
            await delivery.drain(3)
        await delivery.close()

    app = FastAPI(title="DungeonBot GPU worker — private", lifespan=lifespan)
    app.state.config = config
    app.state.engine = None
    app.state.ready = False
    app.state.failure = None
    app.state.failure_detail = None
    app.state.models = {}
    app.state.hardware = {"cuda_available": False, "devices": []}
    app.state.delivery = None
    app.state.enrollment_lock = asyncio.Lock()
    app.state.knowledge_slots = asyncio.Semaphore(2)
    app.state.audio_queues = {}
    app.state.scheduler = None
    app.state.table_failure = None
    # session_id -> open audio websockets (closed with 1012 when a tuning change needs a reconnection)
    app.state.audio_sockets = {}

    def table_health():
        engine, scheduler = app.state.engine, app.state.scheduler
        if not scheduler:
            return {"enabled": False, "sessions": 0, "asr": None, "gpu": None,
                    "failure": app.state.table_failure}
        metrics = scheduler.metrics()
        keys = ("model", "compute_type", "model_id", "concurrency", "reloading", "queued", "running", "backlog_ms",
                "run_ms_p50", "queue_ms_p95", "rtf_p50", "jobs", "errors", "last_error")
        return {
            "enabled": True,
            "default_pipeline": config.table_default_pipeline,
            "sessions": len(engine.tables) if engine else 0,
            "asr": {key: metrics.get(key) for key in keys},
            "gpu": scheduler.gpu(),
        }

    async def close_session_sockets(session_id, code=1012, reason="Reconfiguration"):
        for ws in list(app.state.audio_sockets.get(session_id, ())):
            with contextlib.suppress(Exception):
                await ws.close(code, reason)

    def health():
        delivery = app.state.delivery
        engine = app.state.engine
        return {
            "ready": app.state.ready and bool(delivery and delivery.healthy),
            "mode": config.app_mode,
            "models": app.state.models,
            "hardware": app.state.hardware,
            "classification": engine.classifier.health() if engine else None,
            "failure": app.state.failure,
            "detail": app.state.failure_detail,
            "remote_llm": {
                "enabled": config.remote_llm_enabled and (config.llm_provider == "remote" or config.text_processing_mode == "split"),
                "provider": config.remote_llm_provider_label if config.llm_provider == "remote" or config.text_processing_mode == "split" else None,
            },
            "metrics": {
                "active_streams": len(engine.streams) if engine else 0,
                "frames_processed": engine.frames if engine else 0,
                "gaps": engine.gaps if engine else 0,
                "pending_events": delivery.inflight if delivery else 0,
                "event_acks": delivery.acknowledged if delivery else 0,
                "event_retries": delivery.retries if delivery else 0,
                "event_queue_size": delivery.queue.qsize() if delivery else 0,
                "audio_queue_frames": sum(queue.qsize() for queue in app.state.audio_queues.values()),
                "audio_queue_capacity_frames": config.queue_frames,
                **process_metrics(),
            },
            "inference_type": "pseudo-streaming fallback"
            if config.asr_backend == "faster_whisper"
            else "native-streaming",
            "table": table_health(),
        }

    @app.get("/health/live")
    async def live():
        return {"live": True}

    @app.get("/health/ready", dependencies=[Depends(authenticate)])
    async def ready():
        data = health()
        return JSONResponse(data, status_code=200 if data["ready"] else 503)

    @app.get("/internal/health", dependencies=[Depends(authenticate)])
    async def internal_health():
        if config.vm_private_transport == "local_host" and app.state.engine:
            await app.state.engine.classifier.probe()
        return health()

    @app.post("/internal/control", dependencies=[Depends(authenticate)])
    async def control(data: Control):
        if not app.state.engine:
            raise HTTPException(503, "Moteurs indisponibles")
        if data.action == "detach" and data.session_id and config.vm_private_transport == "local_host":
            # Drop transient material at a network boundary, but permit a fresh
            # consent-checked hello after reconnecting the same lobby.
            session_id = str(data.session_id)
            await app.state.delivery.erase(session_ids=[session_id])
            await app.state.engine.erase(session_ids=[session_id], keep_archive=True)
            app.state.delivery.erased_sessions.discard(session_id)
            if not app.state.delivery.inflight:
                app.state.delivery.healthy = True
            return {"detached": True}
        if data.action == "stop" and data.session_id:
            try:
                return await app.state.engine.stop(str(data.session_id))
            except TimeoutError:
                raise HTTPException(503, "Événements non encore acquittés par la VM") from None
        if data.action == "revoke_person" and data.person_id:
            app.state.engine.revoke(str(data.person_id))
            return {"revoked": True}
        if data.action == "refresh_person" and data.person_id:
            if data.candidate and data.candidate.person_id != data.person_id:
                raise HTTPException(422, "Identité de référence différente")
            app.state.engine.refresh_person(str(data.person_id), data.candidate.model_dump(mode="json") if data.candidate else None, [str(value) for value in data.session_ids])
            return {"refreshed": True}
        if data.action == "erase":
            targets = {key: [str(value) for value in getattr(data, key)] for key in ("person_ids", "stream_ids", "session_ids")}
            await app.state.delivery.erase(**targets)
            return await app.state.engine.erase(**targets)
        if data.action == "tuning" and data.session_id:
            from pydantic import ValidationError

            session_id = str(data.session_id)
            try:
                result = await app.state.engine.update_table_tuning(session_id, data.tuning or {})
            except (ValidationError, ValueError):
                raise HTTPException(422, "Réglages invalides") from None
            if result is None:
                raise HTTPException(404, "Pas de chaîne table pour cette session")
            if result["reconnect"]:
                # The VM reconnects the phones with a fresh hello carrying the new tuning.
                app.state.engine.spawn(close_session_sockets(session_id))
            return result
        if data.action == "context" and data.session_id:
            # GM lobby context (campaign, characters, previous sessions): curation prompt, live.
            return app.state.engine.update_table_context(str(data.session_id), data.context or "")
        if data.action == "calibration" and data.session_id:
            table = app.state.engine.tables.get(str(data.session_id))
            if table is None:
                raise HTTPException(404, "Pas de chaîne table pour cette session")
            if not data.calibration or not isinstance(data.calibration.get("op"), str):
                raise HTTPException(422, "Opération de calibration requise")
            try:
                return table.calibration(data.calibration)
            except (ValueError, KeyError, TypeError):
                raise HTTPException(422, "Opération de calibration invalide") from None
        raise HTTPException(422, "Identifiant requis")

    @app.post("/internal/table/status", dependencies=[Depends(authenticate)])
    async def table_status(data: TableStatusRequest):
        engine = app.state.engine
        table = engine.tables.get(str(data.session_id)) if engine else None
        if table is None:
            raise HTTPException(404, "Pas de chaîne table pour cette session")
        status = table.status()
        if data.trace:
            status = {**status, "trace": table.trace()}
        return status

    @app.post("/internal/transcribe", dependencies=[Depends(authenticate)])
    async def transcribe(data: TranscribeRequest):
        from .table.scheduler import PRIORITY_VOICE_QUESTION, ASRDropped, ASRJob

        scheduler = app.state.scheduler
        if not app.state.ready or scheduler is None:
            raise HTTPException(503, "Transcription indisponible")
        try:
            pcm = base64.b64decode(data.pcm, validate=True)
        except (ValueError, binascii.Error):
            raise HTTPException(422, "PCM invalide") from None
        seconds = len(pcm) / 32000
        if len(pcm) % 2 or not config.transcribe_min_seconds <= seconds <= config.transcribe_max_seconds:
            raise HTTPException(
                422, f"PCM16 16 kHz mono de {config.transcribe_min_seconds:g} à {config.transcribe_max_seconds:g} secondes requis")
        import numpy as np

        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
        pcm = b""
        session_id = str(data.session_id) if data.session_id else None
        tuning = app.state.engine.table_tunings.get(session_id) if app.state.engine and session_id else None
        job = ASRJob(
            audio=audio,
            priority=PRIORITY_VOICE_QUESTION,
            session_id=session_id,
            prompt=app.state.engine.table_prompt(session_id) if app.state.engine and session_id else None,
            beam_size=tuning.asr_beam_size if tuning else 1,
            hallucination_filter=tuning.asr_hallucination_filter if tuning else True,
            no_speech_drop=tuning.asr_no_speech_drop if tuning else 0.6,
            logprob_drop=tuning.asr_logprob_drop if tuning else -1.0,
            label="voice",
        )
        try:
            result = await asyncio.wait_for(scheduler.submit(job), config.transcribe_max_seconds + 30)
        except (ASRDropped, TimeoutError):
            raise HTTPException(503, "Transcription interrompue, réessayez") from None
        except RuntimeError:
            raise HTTPException(503, "Transcription indisponible") from None
        return {"text": result.text, "model_id": result.model_id, "queue_ms": round(result.queue_ms),
                "run_ms": round(result.run_ms), "audio_s": round(result.audio_s, 2),
                **({"filtered": result.filtered} if result.filtered else {})}

    @app.post("/internal/enroll", dependencies=[Depends(authenticate)])
    async def enrollment(request: Request):
        if not app.state.ready:
            raise HTTPException(503, "Moteurs indisponibles")
        pcm = bytearray()
        async for chunk in request.stream():
            pcm.extend(chunk)
            if len(pcm) > 60 * 32000:
                raise HTTPException(413, "Maximum 60 secondes")
        if not pcm or len(pcm) % 2:
            raise HTTPException(422, "PCM16 mono requis")
        async with app.state.enrollment_lock:
            result = await enroll(app.state.engine, bytes(pcm))
        pcm.clear()
        if not result["accepted"]:
            return JSONResponse(result, status_code=422)
        return result

    @app.post("/internal/voice-test", dependencies=[Depends(authenticate)])
    async def voice_test(data: VoiceProbe):
        if not app.state.ready:
            raise HTTPException(503, "Moteurs indisponibles")
        try:
            pcm = base64.b64decode(data.pcm, validate=True)
        except (ValueError, binascii.Error):
            raise HTTPException(422, "PCM invalide") from None
        if not 3 * 32000 <= len(pcm) <= 10 * 32000 or len(pcm) % 2:
            raise HTTPException(422, "Échantillon PCM16 de 3 à 10 secondes requis")
        if data.candidate.model_id != app.state.engine.embedding.model_id:
            raise HTTPException(409, "Modèle d’empreinte incompatible ; refaites l’enrôlement")
        async with app.state.enrollment_lock:
            return await probe_voice(app.state.engine, pcm, data.candidate.model_dump(mode="json"))

    @app.post("/internal/assistant", dependencies=[Depends(authenticate)])
    async def assistant(data: AssistantInput):
        if not app.state.ready:
            raise HTTPException(503, "Pile IA locale indisponible")
        try:
            return await assist(app.state.engine, data)
        except (ValueError, httpx.HTTPError) as error:
            logging.getLogger(__name__).warning("Local assistant failed: %s", type(error).__name__)
            raise HTTPException(503, "Assistant local indisponible ou réponse non vérifiable") from None

    @app.post("/internal/knowledge", dependencies=[Depends(authenticate)])
    async def knowledge(data: KnowledgeRequest):
        if not app.state.ready or app.state.knowledge_slots.locked():
            raise HTTPException(503, "Agent documentaire local occupé ou indisponible")
        try:
            async with app.state.knowledge_slots:
                return await answer_knowledge(app.state.engine, data)
        except (ValueError, httpx.HTTPError):
            raise HTTPException(503, "Réponse documentaire locale inexploitable") from None

    @app.websocket("/internal/audio")
    async def audio(ws: WebSocket):
        expected = "Bearer " + config.service_secret
        if not config.service_secret or not secrets.compare_digest(
            ws.headers.get("authorization", ""), expected
        ):
            await ws.close(4401)
            return
        if not app.state.ready:
            await ws.close(1013)
            return
        await ws.accept()
        stream = None
        reader_task, consumer_task = None, None
        queue: asyncio.Queue[bytes | str | None] = asyncio.Queue(maxsize=config.queue_frames)
        try:
            hello = Hello.model_validate_json(await asyncio.wait_for(ws.receive_text(), 5))
            if hello.mode == "production" and config.app_mode != "production":
                raise ValueError("Production VM cannot use demo worker")
            stream = await app.state.engine.open(hello.model_dump(mode="json"))
            app.state.audio_queues[stream.stream_id] = queue
            app.state.audio_sockets.setdefault(stream.session_id, set()).add(ws)
            await ws.send_json({"type": "hello_ack", "mode": config.app_mode, "models": app.state.models})

            async def reader():
                while True:
                    message = await ws.receive()
                    if message["type"] == "websocket.disconnect":
                        await queue.put(None)
                        return
                    content = message.get("bytes") or message.get("text")
                    if isinstance(content, bytes) and len(content) > 1298:
                        raise ValueError("frame too large")
                    if isinstance(content, str) and len(content) > 4096:
                        raise ValueError("control too large")
                    await asyncio.wait_for(queue.put(content), 2)

            async def consumer():
                while True:
                    item = await queue.get()
                    try:
                        if item is None:
                            return
                        if stream.erased:
                            await ws.close(4403)
                            return
                        if isinstance(item, str):
                            import json

                            control = json.loads(item)
                            kind = control.get("type")
                            if kind == "close":
                                await stream.finish()
                                await app.state.delivery.drain(8)
                                await ws.send_json({"type": "close_ack"})
                                return
                            if kind == "alignment":
                                await stream.align(control)
                            else:
                                await stream.control(kind)
                        else:
                            await stream.feed(item)
                    finally:
                        queue.task_done()

            reader_task = asyncio.create_task(reader())
            consumer_task = asyncio.create_task(consumer())
            done, _ = await asyncio.wait({reader_task, consumer_task}, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            if reader_task in done and consumer_task not in done:
                await asyncio.wait_for(consumer_task, config.stream_flush_timeout_seconds)
        except (WebSocketDisconnect, TimeoutError, ValueError, RuntimeError):
            if stream:
                app.state.engine.gaps += 1
                with contextlib.suppress(Exception):
                    await app.state.delivery.publish(
                        app.state.engine.event(
                            stream.session_id,
                            "audio.gap",
                            metadata={"stream_id": stream.stream_id, "reason": "worker_stream_interrupted"},
                        )
                    )
        finally:
            for task in (reader_task, consumer_task):
                if task:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
            if stream:
                app.state.audio_queues.pop(stream.stream_id, None)
                sockets = app.state.audio_sockets.get(stream.session_id)
                if sockets is not None:
                    sockets.discard(ws)
                    if not sockets:
                        app.state.audio_sockets.pop(stream.session_id, None)
                with contextlib.suppress(Exception):
                    await stream.finish()
            with contextlib.suppress(Exception):
                await ws.close()

    return app


def app_factory():
    return create_app()
