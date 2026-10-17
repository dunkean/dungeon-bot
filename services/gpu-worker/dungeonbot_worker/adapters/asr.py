import asyncio
import base64
import contextlib
import json

import numpy as np
import websockets

from .base import ASRUpdate


class VoxtralBackend:
    """Native vLLM realtime wire protocol, verified against the upstream example.

    Temperature is fixed to zero by the realtime server implementation. The 480ms
    delay is in the checkpoint tokenizer configuration, not an invented WS field.
    Per-turn sockets bound context and release engine state after silence.
    """

    def __init__(self, config):
        self.model_id = config.asr_model
        self.url = config.voxtral_url
        self.headers = {"Authorization": "Bearer " + config.voxtral_api_key} if config.voxtral_api_key else {}
        self.finalize_timeout = config.asr_finalize_timeout_seconds

    async def warmup(self):
        stream = await self.open(lambda _: asyncio.sleep(0))
        for _ in range(2):
            await stream.feed(b"\0" * 32000)
        await stream.finish(timeout=30)

    async def open(self, callback):
        stream = VoxtralStream(self, callback)
        await stream.start()
        return stream


class VoxtralStream:
    def __init__(self, backend, callback):
        self.backend, self.callback = backend, callback
        self.text = ""
        self.done = asyncio.Event()
        self.error = None
        self.ws = None
        self.receiver = None

    async def start(self):
        self.ws = await websockets.connect(
            self.backend.url,
            additional_headers=self.backend.headers,
            open_timeout=10,
            proxy=None,
            max_size=1024 * 1024,
            max_queue=32,
        )
        created = json.loads(await asyncio.wait_for(self.ws.recv(), 10))
        if created.get("type") != "session.created":
            await self.ws.close()
            raise RuntimeError("vLLM did not create a realtime session")
        await self.ws.send(json.dumps({"type": "session.update", "model": self.backend.model_id}))
        # Start generation before audio is appended: native realtime, not batch windows.
        await self.ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
        self.receiver = asyncio.create_task(self.receive())

    async def receive(self):
        try:
            async for raw in self.ws:
                event = json.loads(raw)
                kind = event.get("type")
                if kind == "transcription.delta":
                    if not event["delta"]:
                        continue
                    self.text += event["delta"]
                    await self.callback(ASRUpdate(self.text, False, self.backend.model_id))
                elif kind == "transcription.replace":
                    self.text = event["text"]
                    await self.callback(ASRUpdate(self.text, False, self.backend.model_id))
                elif kind == "transcription.done":
                    self.text = event["text"]
                    await self.callback(ASRUpdate(self.text, True, self.backend.model_id))
                    self.done.set()
                    return
                elif kind == "error":
                    raise RuntimeError("vLLM realtime inference error")
            if not self.done.is_set():
                raise RuntimeError("vLLM closed before transcription.done")
        except Exception as error:
            self.error = error
            self.done.set()

    async def feed(self, pcm):
        if self.error:
            raise self.error
        await asyncio.wait_for(
            self.ws.send(
                json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode()})
            ),
            2,
        )

    async def finish(self, timeout=None):
        try:
            await self.ws.send(json.dumps({"type": "input_audio_buffer.commit", "final": True}))
            await asyncio.wait_for(self.done.wait(), timeout or self.backend.finalize_timeout)
            if self.error:
                raise self.error
        finally:
            await self.close()

    async def close(self):
        if self.receiver and not self.receiver.done():
            self.receiver.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.receiver
        if self.ws:
            await self.ws.close()


class WhisperBackend:
    """Explicit pseudo-streaming fallback over bounded VAD turns."""

    def __init__(self, config):
        from faster_whisper import WhisperModel

        self.model_id = "faster-whisper:large-v3-turbo"
        self.model = WhisperModel("large-v3-turbo", device="cuda", compute_type="float16")
        self.language = None if config.asr_language == "auto" else config.asr_language
        self.lock = asyncio.Lock()

    async def warmup(self):
        await asyncio.to_thread(self.transcribe, np.zeros(16000, dtype=np.float32))

    def transcribe(self, audio):
        segments, _ = self.model.transcribe(
            audio,
            language=self.language,
            beam_size=1,
            temperature=0,
            vad_filter=False,
            condition_on_previous_text=False,
        )
        return " ".join(s.text.strip() for s in segments)

    async def open(self, callback):
        return WhisperStream(self, callback)


class WhisperStream:
    def __init__(self, backend, callback):
        self.backend, self.callback = backend, callback
        self.audio = bytearray()
        self.last_decode = 0

    async def decode(self, final):
        audio = np.frombuffer(self.audio, dtype="<i2").astype(np.float32) / 32768
        async with self.backend.lock:
            text = await asyncio.to_thread(self.backend.transcribe, audio)
        await self.callback(ASRUpdate(text, final, self.backend.model_id))

    async def feed(self, pcm):
        if len(self.audio) + len(pcm) > 25 * 32000:
            raise RuntimeError("fallback ASR buffer exceeded")
        self.audio.extend(pcm)
        if len(self.audio) - self.last_decode >= 2 * 32000:
            self.last_decode = len(self.audio)
            await self.decode(False)

    async def finish(self):
        if self.audio:
            await self.decode(True)
        self.audio.clear()

    async def close(self):
        self.audio.clear()


class QwenBackend(VoxtralBackend):
    """Connect to the isolated official Qwen vLLM streaming bridge.

    qwen-asr pins Transformers 4.57.6; Nemotron needs Transformers 5.x. Keeping
    these runtimes in separate processes preserves both official integrations.
    """

    def __init__(self, config):
        self.model_id = config.asr_model if config.asr_model.startswith("Qwen/") else "Qwen/Qwen3-ASR-0.6B"
        self.url = config.qwen_url
        self.headers = {"Authorization": "Bearer " + config.service_secret}
        self.finalize_timeout = config.asr_finalize_timeout_seconds


class MockBackend:
    """Deterministic fixture strings, only constructed for APP_MODE=demo/test."""

    model_id = "DEMO-synthetic-fixture-not-speech-recognition"

    def __init__(self, transcript=None):
        self.transcript = "[DÉMO] " + transcript if transcript else "[DÉMO] Je tente de crocheter la serrure."

    async def warmup(self):
        pass

    async def open(self, callback):
        return MockStream(self, callback)


class MockStream:
    def __init__(self, backend, callback):
        self.backend, self.callback = backend, callback
        self.samples = 0
        self.partial_sent = False

    async def feed(self, pcm):
        self.samples += len(pcm) // 2
        if self.samples >= 8000 and not self.partial_sent:
            self.partial_sent = True
            partial = "[DÉMO] Je tente" if self.backend.transcript == "[DÉMO] Je tente de crocheter la serrure." else self.backend.transcript[:max(15, len(self.backend.transcript) // 2)]
            await self.callback(ASRUpdate(partial, False, self.backend.model_id))

    async def finish(self):
        if self.samples:
            await self.callback(
                ASRUpdate(self.backend.transcript, True, self.backend.model_id)
            )

    async def close(self):
        pass
