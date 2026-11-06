"""Worker integration of the multi-phone table pipeline (docs/TABLE_PIPELINE.md sections 7 and 10).

Fake TableSession and fake ASR scheduler: no model, no GPU, no network.
"""
import asyncio
import base64
from types import SimpleNamespace
from uuid import uuid4

import httpx
import numpy as np
import pytest
from dungeonbot_contracts import WorkerEvent
from dungeonbot_contracts.audio import AudioPacket
from dungeonbot_contracts.table_tuning import TableTuning, needs_reconnect
from dungeonbot_host.bridge import Bridge
from dungeonbot_host.main import worker_environment
from dungeonbot_worker.adapters.asr import MockBackend
from dungeonbot_worker.adapters.diarization import MockDiarBackend
from dungeonbot_worker.adapters.voice import MockEmbedding, MockVAD
from dungeonbot_worker.classification import Classifier
from dungeonbot_worker.config import WorkerSettings
from dungeonbot_worker.main import Control, Hello
from dungeonbot_worker.main import create_app as worker_app
from dungeonbot_worker.pipeline import SessionPipeline
from dungeonbot_worker.table.types import CurationItem

SECRET = "s" * 40
AUTH = {"Authorization": "Bearer " + SECRET}


class MemoryDelivery:
    def __init__(self):
        self.events = []
        self.healthy = True
        self.inflight = self.acknowledged = self.retries = 0
        self.queue = asyncio.Queue()
        self.erased_sessions = set()

    async def publish(self, data):
        self.events.append(WorkerEvent.model_validate(data).model_dump(mode="json"))

    async def drain(self, timeout=8):
        pass

    async def erase(self, **targets):
        self.erased_sessions.update(targets.get("session_ids", []))


class FakeTable:
    instances = []

    def __init__(self, session_id, tuning, deps):
        self.session_id, self.tuning, self.deps = session_id, tuning, deps
        self.phones, self.muted, self.ingested, self.gaps = {}, {}, [], []
        self.people = None
        self.revoked, self.calibrations = [], []
        self.started = self.flushed = False
        self.closed = None
        FakeTable.instances.append(self)

    def add_phone(self, stream_id, owner_person_id):
        self.phones[stream_id] = owner_person_id

    def remove_phone(self, stream_id):
        self.phones.pop(stream_id, None)

    def set_phone_muted(self, stream_id, muted):
        self.muted[stream_id] = muted

    def ingest(self, stream_id, sample_index, session_ms, pcm):
        self.ingested.append((stream_id, sample_index, session_ms, len(pcm)))

    def gap(self, stream_id):
        self.gaps.append(stream_id)

    def set_people(self, *, roster, candidates, dictionary, remote_opt_in, notes=None):
        self.people = {"roster": roster, "candidates": candidates, "dictionary": dictionary,
                       "remote_opt_in": remote_opt_in}
        self.notes = notes

    def set_notes(self, notes):
        self.notes = notes

    def revoke_person(self, person_id):
        self.revoked.append(person_id)

    def update_tuning(self, tuning):
        old, self.tuning = self.tuning, tuning
        return {"applied": sorted(k for k in tuning.model_dump() if old.model_dump()[k] != tuning.model_dump()[k]),
                "reconnect": needs_reconnect(old, tuning)}

    def calibration(self, op):
        self.calibrations.append(op)
        if op.get("op") == "bogus":
            raise ValueError("unknown op")
        return {"ok": True, "op": op["op"]}

    async def start(self):
        self.started = True

    async def flush(self):
        self.flushed = True

    async def close(self, *, erase, keep_archive=False):
        self.closed = "detach" if keep_archive else "erase" if erase else "close"

    def status(self):
        return {"session_id": self.session_id, "pipeline": "table", "phones": list(self.phones)}

    def trace(self):
        return {"ticks": []}

    async def publish_curation(self, result):
        pass


class FakeScheduler:
    def __init__(self):
        self.model, self.compute_type, self.concurrency = "large-v3-turbo", "float16", 2
        self.model_id = "mock:large-v3-turbo/float16"
        self.jobs, self.cancelled, self.reloads = [], [], []

    async def submit(self, job):
        self.jobs.append(job)
        return SimpleNamespace(text="Combien de dégâts fait une boule de feu ?", model_id=self.model_id,
                               queue_ms=1.2, run_ms=40.0, audio_s=len(job.audio) / 16000, filtered=None)

    def cancel_session(self, session_id):
        self.cancelled.append(session_id)

    async def reconfigure(self, *, model, compute_type, concurrency):
        self.reloads.append((model, compute_type, concurrency))
        self.model, self.compute_type, self.concurrency = model, compute_type, concurrency
        return True

    def metrics(self):
        return {"model": self.model, "compute_type": self.compute_type, "concurrency": self.concurrency,
                "reloading": False, "queued": 0, "running": 0, "backlog_ms": 0, "jobs": len(self.jobs)}

    def gpu(self):
        return None


def settings(**overrides):
    values = dict(_env_file=None, app_mode="test", asr_backend="mock", diar_backend="mock",
                  embedding_backend="mock", llm_provider="disabled", service_secret=SECRET,
                  table_default_pipeline="legacy")
    values.update(overrides)
    return WorkerSettings(**values)


def engine(config=None, scheduler="fake"):
    config = config or settings()
    return SessionPipeline(
        config, MockBackend(), MockDiarBackend(), MockEmbedding(), lambda: MockVAD(), Classifier(config),
        MemoryDelivery(), scheduler=FakeScheduler() if scheduler == "fake" else scheduler, table_factory=FakeTable,
    )


def hello(session_id=None, tuning=None, owner=None):
    data = {
        "stream_id": str(uuid4()),
        "session_id": session_id or str(uuid4()),
        "anchor_sample": 0,
        "anchor_ms": 1000,
        "alignment_uncertainty_ms": 10,
        "candidates": [],
        "dictionary": ["Astral"],
        "roster": [{"person_id": owner, "name": "Robin", "character": "Elric", "role": "player"}] if owner else [],
        "owner_person_id": owner,
    }
    if tuning is not None:
        data["tuning"] = tuning
    return data


async def cleanup(pipeline):
    for task in list(pipeline.background):
        task.cancel()
    await asyncio.gather(*pipeline.background, return_exceptions=True)
    await pipeline.classifier.close()


async def test_table_hello_creates_session_and_feeds_engine():
    pipeline = engine()
    owner = str(uuid4())
    stream = await pipeline.open(hello(tuning={"pipeline_mode": "table", "asr_streams": 1}, owner=owner))
    table = pipeline.tables[stream.session_id]
    assert isinstance(table, FakeTable) and table.started
    assert table.tuning.asr_streams == 1
    assert table.phones == {stream.stream_id: owner}
    assert table.people["roster"][0]["name"] == "Robin" and table.people["dictionary"] == ["Astral"]
    # No per-phone diarization / VAD / legacy ASR in table mode.
    assert stream.diar is None and stream.vad is None
    pcm = b"\1\0" * 320
    await stream.feed(AudioPacket(0, 0, pcm).encode())
    await stream.feed(AudioPacket(1, 320, pcm).encode())
    assert table.ingested == [(stream.stream_id, 0, 1000, 640), (stream.stream_id, 320, 1020, 640)]
    # Packet loss: table.gap + visible audio.gap, ingestion continues.
    await stream.feed(AudioPacket(3, 960, pcm).encode())
    assert table.gaps == [stream.stream_id]
    gap = pipeline.delivery.events[-1]
    assert gap["event_type"] == "audio.gap" and gap["end_ms"] - gap["start_ms"] == 20
    assert table.ingested[-1][1] == 960
    await stream.control("mute")
    assert table.muted[stream.stream_id] is True
    await stream.feed(AudioPacket(4, 1280, pcm).encode())
    assert len(table.ingested) == 3
    await stream.control("resume")
    assert table.muted[stream.stream_id] is False
    await stream.align({"anchor_sample": 5000, "anchor_ms": 9000, "sample_period_ms": 1 / 16,
                        "alignment_uncertainty_ms": 10, "discontinuity": True})
    assert table.gaps == [stream.stream_id, stream.stream_id]
    await cleanup(pipeline)


async def test_legacy_hello_is_unchanged():
    pipeline = engine()
    for tuning in ({"pipeline_mode": "legacy"}, None, {}):
        stream = await pipeline.open(hello(tuning=tuning))
        assert stream.table is None and stream.diar is not None and stream.vad is not None
        assert stream.session_id in pipeline.fusions
        await stream.finish()
    assert not pipeline.tables
    # No scheduler (table disabled at startup) -> legacy even when the lobby asks for the table.
    legacy = engine(scheduler=None)
    stream = await legacy.open(hello(tuning={"pipeline_mode": "table"}))
    assert stream.table is None and not legacy.tables
    await stream.finish()
    disabled = engine(settings(table_enabled=False))
    stream = await disabled.open(hello(tuning={"pipeline_mode": "table"}))
    assert stream.table is None and not disabled.tables
    await stream.finish()
    for item in (pipeline, legacy, disabled):
        await cleanup(item)


async def test_default_pipeline_and_session_homogeneity():
    pipeline = engine(settings(table_default_pipeline="table"))
    session_id = str(uuid4())
    first = await pipeline.open(hello(session_id))
    assert first.table is not None
    # A second phone of the same lobby joins the same table even if its hello says legacy.
    second = await pipeline.open(hello(session_id, tuning={"pipeline_mode": "legacy"}))
    assert second.table is first.table and len(first.table.phones) == 2
    # A legacy lobby stays legacy for its other phones.
    other = str(uuid4())
    legacy = await pipeline.open(hello(other, tuning={"pipeline_mode": "legacy"}))
    joined = await pipeline.open(hello(other, tuning={"pipeline_mode": "table"}))
    assert legacy.table is None and joined.table is None and other not in pipeline.tables
    for stream in (legacy, joined):
        await stream.finish()
    await cleanup(pipeline)


async def test_invalid_hello_tuning_never_refuses_the_microphone():
    pipeline = engine()
    stream = await pipeline.open(hello(tuning={"pipeline_mode": "table", "asr_streams": 99, "seg_silence_ms": 400,
                                               "unknown_key": 1}))
    tuning = pipeline.table_tunings[stream.session_id]
    assert tuning.asr_streams == TableTuning().asr_streams and tuning.seg_silence_ms == 400
    await cleanup(pipeline)


async def test_phone_leaving_keeps_table_for_reconnection():
    pipeline = engine()
    data = hello(tuning={"pipeline_mode": "table"})
    stream = await pipeline.open(data)
    table = stream.table
    await stream.finish()
    assert stream.stream_id not in table.phones and pipeline.tables[stream.session_id] is table
    assert stream.session_id in pipeline.table_close_tasks
    # Reconnection (new stream id) joins the same table and cancels the idle close.
    again = await pipeline.open(hello(stream.session_id, tuning={"pipeline_mode": "table", "seg_silence_ms": 450}))
    assert again.table is table and stream.session_id not in pipeline.table_close_tasks
    assert table.tuning.seg_silence_ms == 450
    await pipeline.stop(stream.session_id)
    assert table.flushed
    await cleanup(pipeline)


async def test_idle_table_is_flushed_and_closed_after_grace():
    pipeline = engine(settings(table_idle_close_seconds=2))
    stream = await pipeline.open(hello(tuning={"pipeline_mode": "table"}))
    table = stream.table
    await stream.finish()
    async with asyncio.timeout(6):
        while table.closed is None:
            await asyncio.sleep(0.05)
    assert table.flushed and table.closed == "close" and stream.session_id not in pipeline.tables
    await cleanup(pipeline)


async def test_emit_revisions_peek_and_prune_retention():
    pipeline = engine()
    stream = await pipeline.open(hello(tuning={"pipeline_mode": "table"}))
    deps = stream.table.deps
    utterance_id = str(uuid4())
    await deps.emit("utterance.partial", utterance_id, {"start_ms": 0, "end_ms": 500, "text": "je"})
    await deps.emit("utterance.final", utterance_id, {"start_ms": 0, "end_ms": 900, "text": "je tente"})
    events = [e for e in pipeline.delivery.events if e["utterance_id"] == utterance_id]
    assert [e["revision"] for e in events] == [1, 2]
    assert events[1]["idempotency_key"].endswith(":2:utterance.final")
    assert deps.next_revision_peek(utterance_id) == 2 and deps.next_revision_peek(str(uuid4())) == 0
    pipeline.prune()
    assert pipeline.revisions[utterance_id] == 2  # still referenced by the live table
    await cleanup(pipeline)


async def test_erase_purges_table_session():
    pipeline = engine()
    stream = await pipeline.open(hello(tuning={"pipeline_mode": "table"}))
    table, session_id = stream.table, stream.session_id
    utterance_id = str(uuid4())
    await table.deps.emit("utterance.final", utterance_id, {"start_ms": 0, "end_ms": 900, "text": "x"})
    assert await pipeline.erase(session_ids=[session_id]) == {"erased": True}
    assert table.closed == "erase" and session_id not in pipeline.tables
    assert pipeline.scheduler.cancelled == [session_id]
    assert utterance_id not in pipeline.revisions
    assert session_id not in pipeline.table_people and session_id not in pipeline.table_tunings
    assert not pipeline.streams and stream.erased
    await cleanup(pipeline)


async def test_losing_the_site_purges_the_table_but_keeps_its_archive(tmp_path):
    """A network loss between the PC and the site must not cost the evening's archive."""
    from dungeonbot_worker.table.engine import TableSession

    pipeline = engine(settings(table_archive_dir=str(tmp_path)))
    pipeline.table_factory = TableSession
    stream = await pipeline.open(hello(tuning={"pipeline_mode": "table"}))
    session_id = stream.session_id
    await stream.feed(AudioPacket(0, 0, b"\1\0" * 320).encode())
    assert await pipeline.erase(session_ids=[session_id], keep_archive=True) == {"erased": True}
    assert session_id not in pipeline.tables and not pipeline.streams
    [directory] = list(tmp_path.iterdir())
    assert (directory / "audio" / f"{stream.stream_id}.wav").stat().st_size > 44
    assert (directory / "meta.json").exists()
    await pipeline.erase(session_ids=[session_id])  # a real erasure still takes it
    assert not list(tmp_path.iterdir())
    await cleanup(pipeline)


async def test_erase_stream_and_person_reach_the_table():
    pipeline = engine()
    session_id, person = str(uuid4()), str(uuid4())
    one = await pipeline.open(hello(session_id, tuning={"pipeline_mode": "table"}, owner=person))
    two = await pipeline.open(hello(session_id))
    table = one.table
    await pipeline.erase(stream_ids=[one.stream_id], person_ids=[person])
    assert one.stream_id not in table.phones and two.stream_id in table.phones
    assert table.revoked == [person] and table.closed is None
    pipeline.refresh_person(person, None, [session_id])
    assert table.people is not None
    await cleanup(pipeline)


async def test_classify_fallback_and_curation_factory():
    pipeline = engine()
    stream = await pipeline.open(hello(tuning={"pipeline_mode": "table"}))
    session_id = stream.session_id
    item = CurationItem(str(uuid4()), 1, 0, 900, "Je tente de crocheter la serrure.", [], [], None, False, 0.0)
    result = await stream.table.deps.classify_fallback(item)
    assert result.clean_text == item.text and result.model_id == "classification-disabled"
    assert result.person_id is None and result.needs_review and not result.discard and not result.speaker_changed
    # No cloud text processing -> no batcher: the engine uses classify_fallback.
    assert stream.table.deps.curation_factory(stream.table) is None
    await pipeline.update_table_tuning(session_id, {"cur_mode": "off"})
    result = await stream.table.deps.classify_fallback(item)
    assert result.model_id == "curation-off" and result.clean_text == item.text
    await cleanup(pipeline)


def route_app(pipeline=None, scheduler="fake"):
    config = settings()
    app = worker_app(config)
    pipeline = pipeline or engine(config, scheduler=scheduler)
    app.state.engine, app.state.scheduler, app.state.delivery = pipeline, pipeline.scheduler, pipeline.delivery
    app.state.ready = True
    return app


class FakeSocket:
    def __init__(self):
        self.closed = None

    async def close(self, code=1000, reason=None):
        self.closed = code


async def test_control_tuning_calibration_and_status_routes():
    app = route_app()
    pipeline = app.state.engine
    stream = await pipeline.open(hello(tuning={"pipeline_mode": "table"}))
    session_id = stream.session_id
    socket = FakeSocket()
    app.state.audio_sockets[session_id] = {socket}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://worker") as client:
        assert (await client.post("/internal/control", json={"action": "tuning", "session_id": session_id,
                                                            "tuning": {}})).status_code == 401
        live = await client.post("/internal/control", headers=AUTH, json={
            "action": "tuning", "session_id": session_id, "tuning": {"seg_silence_ms": 400}})
        assert live.status_code == 200, live.text
        assert live.json()["applied"] == ["seg_silence_ms"] and live.json()["reconnect"] is False
        assert socket.closed is None
        # Model reload only: background reconfigure, no microphone reconnection.
        reload = await client.post("/internal/control", headers=AUTH, json={
            "action": "tuning", "session_id": session_id, "tuning": {"asr_model": "large-v3"}})
        assert reload.json()["reconnect"] is False and reload.json()["reloading"] is True
        await asyncio.gather(*pipeline.background, return_exceptions=True)
        assert app.state.scheduler.reloads == [("large-v3", "float16", 2)]
        # Capture change: streams closed with 1012 so the VM reconnects them with the new hello.
        capture = await client.post("/internal/control", headers=AUTH, json={
            "action": "tuning", "session_id": session_id, "tuning": {"capture_auto_gain": True}})
        assert capture.json()["reconnect"] is True
        await asyncio.sleep(0)
        await asyncio.gather(*pipeline.background, return_exceptions=True)
        assert socket.closed == 1012
        bad = await client.post("/internal/control", headers=AUTH, json={
            "action": "tuning", "session_id": session_id, "tuning": {"asr_streams": 9}})
        assert bad.status_code == 422
        missing = await client.post("/internal/control", headers=AUTH, json={
            "action": "tuning", "session_id": str(uuid4()), "tuning": {"seg_silence_ms": 400}})
        assert missing.status_code == 404
        calibration = await client.post("/internal/control", headers=AUTH, json={
            "action": "calibration", "session_id": session_id,
            "calibration": {"op": "start_step", "step_id": "s1", "person_id": str(uuid4()), "style": "player"}})
        assert calibration.status_code == 200 and calibration.json() == {"ok": True, "op": "start_step"}
        assert stream.table.calibrations[0]["op"] == "start_step"
        assert (await client.post("/internal/control", headers=AUTH, json={
            "action": "calibration", "session_id": session_id, "calibration": {"op": "bogus"}})).status_code == 422
        assert (await client.post("/internal/control", headers=AUTH, json={
            "action": "calibration", "session_id": str(uuid4()), "calibration": {"op": "cancel"}})).status_code == 404
        status = await client.post("/internal/table/status", headers=AUTH, json={"session_id": session_id})
        assert status.status_code == 200 and status.json()["pipeline"] == "table" and "trace" not in status.json()
        traced = await client.post("/internal/table/status", headers=AUTH, json={"session_id": session_id, "trace": True})
        assert traced.json()["trace"] == {"ticks": []}
        assert (await client.post("/internal/table/status", headers=AUTH,
                                  json={"session_id": str(uuid4())})).status_code == 404
        health = (await client.get("/internal/health", headers=AUTH)).json()
        assert health["table"]["enabled"] is True and health["table"]["sessions"] == 1
    await cleanup(pipeline)


async def test_transcribe_route_uses_voice_priority_and_campaign_prompt():
    app = route_app()
    pipeline = app.state.engine
    owner = str(uuid4())
    stream = await pipeline.open(hello(tuning={"pipeline_mode": "table"}, owner=owner))
    pcm = (np.sin(np.arange(16000) * 2 * np.pi * 220 / 16000) * 5000).astype("<i2").tobytes()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://worker") as client:
        response = await client.post("/internal/transcribe", headers=AUTH, json={
            "session_id": stream.session_id, "pcm": base64.b64encode(pcm).decode()})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["text"].startswith("Combien") and body["audio_s"] == 1.0
        assert set(body) >= {"text", "model_id", "queue_ms", "run_ms", "audio_s"}
        job = app.state.scheduler.jobs[-1]
        assert job.priority == 0 and job.label == "voice" and job.session_id == stream.session_id
        assert job.prompt and "Elric" in job.prompt
        anonymous = await client.post("/internal/transcribe", headers=AUTH, json={"pcm": base64.b64encode(pcm).decode()})
        assert anonymous.status_code == 200 and app.state.scheduler.jobs[-1].prompt is None
        assert (await client.post("/internal/transcribe", headers=AUTH, json={"pcm": "%%%"})).status_code == 422
        assert (await client.post("/internal/transcribe", headers=AUTH,
                                  json={"pcm": base64.b64encode(b"\0" * 3200).decode()})).status_code == 422
        assert (await client.post("/internal/transcribe", json={"pcm": base64.b64encode(pcm).decode()})).status_code == 401
    await cleanup(pipeline)
    no_scheduler = route_app(scheduler=None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=no_scheduler), base_url="http://worker") as client:
        response = await client.post("/internal/transcribe", headers=AUTH, json={"pcm": base64.b64encode(pcm).decode()})
        assert response.status_code == 503
    await cleanup(no_scheduler.state.engine)


def test_hello_and_control_models_accept_table_fields():
    data = {"type": "hello", "schema_version": 1, "session_id": str(uuid4()), "stream_id": str(uuid4()),
            "generation": "g" * 20, "candidates": [], "anchor_ms": 0, "anchor_sample": 0,
            "alignment_uncertainty_ms": 10, "mode": "test"}
    assert Hello.model_validate(data).tuning == {}
    assert Hello.model_validate({**data, "tuning": {"pipeline_mode": "table"}}).tuning["pipeline_mode"] == "table"
    assert Control.model_validate({"action": "tuning", "session_id": str(uuid4()), "tuning": {"a": 1}}).tuning
    assert Control.model_validate({"action": "calibration", "session_id": str(uuid4()),
                                   "calibration": {"op": "cancel"}}).calibration == {"op": "cancel"}


async def test_bridge_allows_table_operations_only_for_the_paired_lobby():
    requests = []

    def handler(request):
        requests.append((request.url.path, request.content))
        return httpx.Response(200, json={"ok": True})

    bridge = Bridge("http://127.0.0.1:1", "secret", demo=True)
    await bridge.http.aclose()
    bridge.http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:1")
    bridge.session_id = session_id = str(uuid4())
    try:
        assert await bridge.operation("table_status", {"session_id": session_id, "trace": True}) == {"ok": True}
        assert await bridge.operation("transcribe", {"session_id": session_id, "pcm": "AAAA"}) == {"ok": True}
        assert [path for path, _ in requests] == ["/internal/table/status", "/internal/transcribe"]
        for name in ("table_status", "transcribe"):
            with pytest.raises(ValueError):
                await bridge.operation(name, {"session_id": str(uuid4())})
            with pytest.raises(ValueError):
                await bridge.operation(name, {})
        with pytest.raises(ValueError):
            await bridge.operation("calibrate_everything", {"session_id": session_id})
        assert len(requests) == 2
    finally:
        await bridge.close()


def test_host_environment_enables_table_pipeline(tmp_path, monkeypatch):
    monkeypatch.delenv("DUNGEONBOT_TABLE", raising=False)
    for key in ("TABLE_ENABLED", "TABLE_DEFAULT_PIPELINE", "TABLE_ASR_MODEL", "TABLE_ASR_DEVICE"):
        monkeypatch.delenv(key, raising=False)
    env = worker_environment(tmp_path, tmp_path, {"secret": "s", "key": "k"}, 8095)
    assert env["TABLE_ENABLED"] == "true" and env["TABLE_DEFAULT_PIPELINE"] == "table"
    assert env["TABLE_ASR_MODEL"] == "large-v3-turbo" and env["TABLE_ASR_DEVICE"] == "cuda"
    demo = worker_environment(tmp_path, tmp_path, {"secret": "s", "key": "k"}, 8095, demo=True)
    assert demo["TABLE_DEFAULT_PIPELINE"] == "legacy" and demo["TABLE_ASR_DEVICE"] == "cpu"
    monkeypatch.setenv("DUNGEONBOT_TABLE", "off")
    off = worker_environment(tmp_path, tmp_path, {"secret": "s", "key": "k"}, 8095)
    assert off["TABLE_ENABLED"] == "false" and off["TABLE_DEFAULT_PIPELINE"] == "legacy"
    WorkerSettings(_env_file=None, app_mode="test", table_enabled=env["TABLE_ENABLED"] == "true",
                   table_default_pipeline=env["TABLE_DEFAULT_PIPELINE"])
