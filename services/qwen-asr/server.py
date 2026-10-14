"""Private Qwen bridge exposing the native realtime event vocabulary to the main worker."""

import asyncio
import base64
import contextlib
import json
import secrets
from contextlib import asynccontextmanager

from dungeonbot_contracts.privacy import configure_private_logging
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from runtime import QwenRuntime
from settings import RuntimeSettings


@asynccontextmanager
async def lifespan(app):
    configure_private_logging()
    config = RuntimeSettings.environment()
    app.state.config = config
    app.state.active_streams = 0
    app.state.ready = False
    app.state.runtime = await asyncio.to_thread(QwenRuntime, config)
    await app.state.runtime.warmup()
    app.state.ready = True
    yield


app = FastAPI(lifespan=lifespan)


@app.get("/health/live")
async def live():
    return {"live": True}


@app.get("/health/ready")
async def ready(request: Request):
    if not secrets.compare_digest(request.headers.get("authorization", ""), "Bearer " + app.state.config.service_secret):
        raise HTTPException(401, "Private authentication required")
    return {"ready": app.state.ready, "model": app.state.runtime.model_id, "active_streams": app.state.active_streams}


@app.websocket("/internal/realtime")
async def realtime(ws: WebSocket):
    secret = app.state.config.service_secret
    if not secrets.compare_digest(
        ws.headers.get("authorization", ""), "Bearer " + secret
    ):
        await ws.close(4401)
        return
    if app.state.active_streams >= app.state.config.max_streams:
        await ws.close(4429)
        return
    app.state.active_streams += 1
    async def callback(update):
        if update.final:
            await ws.send_json({"type": "transcription.done", "text": update.text})
        elif update.text.startswith(callback.previous):
            await ws.send_json(
                {"type": "transcription.delta", "delta": update.text[len(callback.previous) :]}
            )
        else:
            # Qwen revises unfixed tokens. Preserve the full replacement explicitly.
            await ws.send_json({"type": "transcription.replace", "text": update.text})
        callback.previous = update.text

    callback.previous = ""
    stream = None
    try:
        await ws.accept()
        await ws.send_json({"type": "session.created"})
        stream = await app.state.runtime.open(callback)
        while True:
            raw = await asyncio.wait_for(ws.receive_text(), 60)
            if len(raw) > 100000:
                raise ValueError("frame too large")
            message = json.loads(raw)
            if message["type"] == "input_audio_buffer.append":
                await stream.feed(base64.b64decode(message["audio"], validate=True))
            elif message["type"] == "input_audio_buffer.commit" and message.get("final"):
                await stream.finish()
                break
            elif message["type"] == "session.update":
                if message["model"] != app.state.runtime.model_id:
                    raise ValueError("model mismatch")
    except (WebSocketDisconnect, ValueError, KeyError, TypeError, TimeoutError, RuntimeError):
        pass
    finally:
        app.state.active_streams -= 1
        if stream:
            await stream.close()
        with contextlib.suppress(RuntimeError):
            await ws.close()
