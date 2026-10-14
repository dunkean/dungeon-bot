"""Isolated bridge contracts with a fake model; actual inference has separate smokes."""
import asyncio
import importlib.util
import json
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1] / "services/qwen-asr"


def module(name):
    specification = importlib.util.spec_from_file_location("test_qwen_" + name, ROOT / (name + ".py"))
    loaded = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(loaded)
    return loaded


def test_qwen_settings_fail_before_model_load_and_hide_bad_secret(monkeypatch):
    settings = module("settings").RuntimeSettings
    monkeypatch.setenv("SERVICE_SECRET", "short-sensitive-value")
    with pytest.raises(ValidationError) as error:
        settings.environment()
    assert "short-sensitive-value" not in str(error.value)
    monkeypatch.setenv("SERVICE_SECRET", "test-runtime-secret-" + "x" * 32)
    monkeypatch.setenv("QWEN_GPU_MEMORY_UTILIZATION", "0.12")
    monkeypatch.setenv("QWEN_MAX_MODEL_LEN", "2048")
    monkeypatch.setenv("QWEN_ENFORCE_EAGER", "true")
    config = settings.environment()
    assert config.gpu_memory_utilization == 0.12 and config.max_model_len == 2048
    monkeypatch.setenv("QWEN_GPU_MEMORY_UTILIZATION", "1.2")
    with pytest.raises(ValidationError):
        settings.environment()


async def test_qwen_stream_preserves_audio_and_revisions_with_bounded_turn(monkeypatch):
    class Model:
        def __init__(self):
            self.audio = []
        def init_streaming_state(self, **kwargs):
            return SimpleNamespace(text="")
        def streaming_transcribe(self, audio, state):
            self.audio.append(audio.copy())
            state.text = "[FIXTURE] phrase provisoire"
        def finish_streaming_transcribe(self, state):
            state.text = "[FIXTURE] phrase finale corrigée"
    model = Model()
    supplied = {}
    def load(**kwargs):
        supplied.update(kwargs)
        return model
    monkeypatch.setitem(sys.modules, "qwen_asr", SimpleNamespace(Qwen3ASRModel=SimpleNamespace(LLM=load)))
    settings = module("settings").RuntimeSettings(service_secret="test-secret-" + "x" * 32)
    runtime = module("runtime").QwenRuntime(settings)
    updates = []
    async def callback(update):
        updates.append(update)
    stream = await runtime.open(callback)
    pcm = np.arange(9600, dtype="<i2").tobytes()
    for offset in range(0, len(pcm), 320):
        await stream.feed(pcm[offset:offset + 320])
    await stream.finish()
    assert len(updates) == 2 and not updates[0].final and updates[-1].final
    assert updates[-1].text == "[FIXTURE] phrase finale corrigée"
    np.testing.assert_array_equal(np.concatenate(model.audio), np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768)
    assert supplied["max_num_seqs"] == 2 and supplied["enforce_eager"]
    assert supplied["mm_processor_cache_gb"] == 0 and not supplied["enable_prefix_caching"]
    await stream.close()
    assert stream.state is None and not stream.pending
    stream = await runtime.open(callback)
    with pytest.raises(ValueError, match="PCM16"):
        await stream.feed(b"x")
    stream.received_bytes = 25 * 32000
    with pytest.raises(ValueError, match="25 seconds"):
        await stream.feed(b"\0\0")
    await stream.close()


async def test_private_qwen_bridge_auth_admission_and_full_replacements(monkeypatch):
    import uvicorn
    import websockets
    from dungeonbot_worker.adapters.asr import QwenBackend
    from dungeonbot_worker.adapters.base import ASRUpdate
    from dungeonbot_worker.config import WorkerSettings
    monkeypatch.setitem(sys.modules, "settings", module("settings"))
    monkeypatch.setitem(sys.modules, "runtime", module("runtime"))
    bridge = module("server")
    config = sys.modules["settings"].RuntimeSettings(service_secret="test-bridge-" + "x" * 32, max_streams=1)
    model_id = "Qwen/Qwen3-ASR-0.6B"
    closed = []
    class Stream:
        def __init__(self, callback):
            self.callback, self.frames = callback, 0
        async def feed(self, pcm):
            if len(pcm) > 32000:
                raise ValueError("PCM16 frame exceeds one second")
            self.frames += 1
            text = "[FIXTURE] premier mot" if self.frames == 1 else "[FIXTURE] autre phrase"
            await self.callback(ASRUpdate(text, False, model_id))
        async def finish(self):
            await self.callback(ASRUpdate("[FIXTURE] finale", True, model_id))
        async def close(self):
            closed.append(True)
    async def open_stream(callback):
        return Stream(callback)
    bridge.app.state.config = config
    bridge.app.state.active_streams = 0
    bridge.app.state.runtime = SimpleNamespace(model_id=model_id, open=open_stream)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(bridge.app, log_level="warning", lifespan="off"))
    running = asyncio.create_task(server.serve(sockets=[sock]))
    async def until(predicate):
        async with asyncio.timeout(3):
            while not predicate():
                await asyncio.sleep(0.01)
    try:
        await until(lambda: server.started)
        url = f"ws://127.0.0.1:{port}/internal/realtime"
        with pytest.raises(websockets.exceptions.InvalidStatus):
            async with websockets.connect(url, proxy=None):
                pass
        headers = {"Authorization": "Bearer " + config.service_secret}
        async with websockets.connect(url, additional_headers=headers, proxy=None) as held:
            assert json.loads(await held.recv())["type"] == "session.created"
            with pytest.raises(websockets.exceptions.InvalidStatus):
                async with websockets.connect(url, additional_headers=headers, proxy=None):
                    pass
        await until(lambda: bridge.app.state.active_streams == 0)
        backend = QwenBackend(WorkerSettings(app_mode="test", qwen_url=url, service_secret=config.service_secret))
        updates = []
        async def callback(update):
            updates.append(update)
        stream = await backend.open(callback)
        await stream.feed(b"\0\0" * 320)
        await stream.feed(b"\0\0" * 320)
        await stream.finish()
        assert [row.text for row in updates] == ["[FIXTURE] premier mot", "[FIXTURE] autre phrase", "[FIXTURE] finale"]
        assert updates[-1].final
        await until(lambda: bridge.app.state.active_streams == 0)
        assert len(closed) == 2
        await backend.warmup()
        await until(lambda: bridge.app.state.active_streams == 0)
        assert len(closed) == 3
    finally:
        server.should_exit = True
        await running
        sock.close()
