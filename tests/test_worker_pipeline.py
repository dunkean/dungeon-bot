import asyncio
from uuid import uuid4

import numpy as np
from cryptography.fernet import Fernet
from dungeonbot_contracts import WorkerEvent
from dungeonbot_contracts.audio import AudioPacket
from dungeonbot_worker.adapters.asr import MockBackend
from dungeonbot_worker.adapters.diarization import MockDiarBackend
from dungeonbot_worker.adapters.voice import MockEmbedding, MockVAD
from dungeonbot_worker.classification import Classifier
from dungeonbot_worker.config import WorkerSettings
from dungeonbot_worker.events import EventDelivery
from dungeonbot_worker.pipeline import SessionPipeline, enroll


class MemoryDelivery:
    def __init__(self):
        self.events = []

    async def publish(self, data):
        self.events.append(WorkerEvent.model_validate(data).model_dump(mode="json"))

    async def drain(self, timeout=8):
        pass


async def engine():
    config = WorkerSettings(
        app_mode="test",
        asr_backend="mock",
        diar_backend="mock",
        embedding_backend="mock",
        llm_provider="disabled",
    )
    return SessionPipeline(
        config,
        MockBackend(),
        MockDiarBackend(),
        MockEmbedding(),
        lambda: MockVAD(),
        Classifier(config),
        MemoryDelivery(),
    )


def hello():
    return {
        "stream_id": str(uuid4()),
        "session_id": str(uuid4()),
        "anchor_sample": 0,
        "anchor_ms": 1000,
        "alignment_uncertainty_ms": 10,
        "candidates": [],
        "dictionary": [],
    }


async def test_pcm_goes_through_vad_diar_asr_partial_final_classification():
    pipeline = await engine()
    stream = await pipeline.open(hello())
    samples = (np.sin(np.arange(32000) * 2 * np.pi * 220 / 16000) * 5000).astype("<i2")
    for sequence, offset in enumerate(range(0, len(samples), 320)):
        await stream.feed(AudioPacket(sequence, offset, samples[offset : offset + 320].tobytes()).encode())
    for sequence in range(100, 140):
        await stream.feed(AudioPacket(sequence, sequence * 320, b"\0" * 640).encode())
    await stream.finish()
    await asyncio.gather(*pipeline.tasks)
    events = pipeline.delivery.events
    partial = next(e for e in events if e["event_type"] == "utterance.partial")
    final = next(e for e in events if e["event_type"] == "utterance.final")
    classification = next(e for e in events if e["event_type"] == "utterance.classification")
    assert partial["utterance_id"] == final["utterance_id"] == classification["utterance_id"]
    assert partial["revision"] < final["revision"] < classification["revision"]
    assert final["start_ms"] >= 1000
    assert final["person_id"] is None
    assert "DÉMO" in final["text"]
    assert "DEMO" in final["model_id"]
    await pipeline.classifier.close()


async def test_gap_generates_visible_event():
    pipeline = await engine()
    stream = await pipeline.open(hello())
    await stream.feed(AudioPacket(0, 0, b"\0" * 640).encode())
    await stream.feed(AudioPacket(2, 640, b"\0" * 640).encode())
    assert pipeline.gaps == 1
    gap = pipeline.delivery.events[0]
    assert gap["event_type"] == "audio.gap"
    assert gap["end_ms"] - gap["start_ms"] == 20
    await stream.finish()
    await pipeline.classifier.close()


async def test_enrollment_rejects_silence_and_accepts_explicit_synthetic_fixture():
    pipeline = await engine()
    result = await enroll(pipeline, b"\0" * 25 * 32000)
    assert not result["accepted"]
    audio = (np.sin(np.arange(25 * 16000) * 2 * np.pi * 220 / 16000) * 5000).astype("<i2")
    result = await enroll(pipeline, audio.tobytes())
    assert result["accepted"] and len(result["embeddings"]) >= 4
    assert result["mode"] == "test" and "DEMO" in result["model_id"]
    await pipeline.classifier.close()


async def test_event_spool_encrypted_reloaded_after_process_restart(tmp_path):
    config = WorkerSettings(
        app_mode="test",
        service_secret="s" * 40,
        worker_event_key=Fernet.generate_key().decode(),
        event_spool_dir=str(tmp_path),
        vm_url="http://127.0.0.1:1",
        llm_provider="disabled",
    )
    delivery = EventDelivery(config)
    event = {"session_id": str(uuid4()), "event_type": "audio.gap", "idempotency_key": "test:durable:1"}
    await delivery.publish(event)
    assert delivery.inflight == 1
    files = list(tmp_path.glob("*.event"))
    assert len(files) == 1
    assert b"audio.gap" not in files[0].read_bytes()
    # Do not rely on live network; verify restart reads and validates the same pending event.
    await delivery.close()
    restarted = EventDelivery(config)
    await restarted.start()
    assert restarted.inflight == 1
    await restarted.close()
