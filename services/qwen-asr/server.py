"""Private Qwen bridge exposing the native realtime event vocabulary to the main worker."""

import asyncio
import base64
import json
import os
import secrets
from contextlib import asynccontextmanager
from types import SimpleNamespace

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from runtime import QwenRuntime


@asynccontextmanager
async def lifespan(app):
    config = SimpleNamespace(asr_model=os.environ.get("QWEN_MODEL", "Qwen/Qwen3-ASR-0.6B"))
    app.state.runtime = await asyncio.to_thread(QwenRuntime, config)
    await app.state.runtime.warmup()
    yield


app = FastAPI(lifespan=lifespan)


@app.websocket("/internal/realtime")
async def realtime(ws: WebSocket):
    secret = os.environ.get("SERVICE_SECRET", "")
    if len(secret) < 32 or not secrets.compare_digest(
        ws.headers.get("authorization", ""), "Bearer " + secret
    ):
        await ws.close(4401)
        return
    await ws.accept()
    await ws.send_json({"type": "session.created"})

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
    stream = await app.state.runtime.open(callback)
    try:
        while True:
            raw = await ws.receive_text()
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
    except (WebSocketDisconnect, ValueError):
        pass
    finally:
        await stream.close()
        await ws.close()
