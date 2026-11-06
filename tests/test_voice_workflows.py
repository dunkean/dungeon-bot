import asyncio
from types import SimpleNamespace
from uuid import uuid4

import httpx
import numpy as np
import pytest
from conftest import Browser, lobby, prepare, register
from dungeonbot import models as m
from dungeonbot.privacy import dispatch_commands
from dungeonbot.realtime import worker_hello
from dungeonbot_worker.config import WorkerSettings
from dungeonbot_worker.pipeline import probe_voice
from sqlalchemy import func, select


async def test_guest_can_reject_only_their_own_final_attribution_and_late_ai_cannot_restore_it(client, app):
    _, session_id = await lobby(client)
    invitation = (await client.post(f"/api/v1/sessions/{session_id}/invite", json={})).json()
    async with Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") as guest:
        await guest.post("/api/v1/invitations/redeem", json={"token": invitation["token"], "display_name": "Voix invitée"})
        person_id = (await guest.get("/api/v1/me")).json()["person"]["id"]
        await prepare(client, session_id)
        await client.post(f"/api/v1/sessions/{session_id}/start")
        async with app.state.db.sessions() as db:
            row = m.Utterance(session_id=session_id, person_id=person_id, start_ms=0, end_ms=1000,
                              text="Texte conservé", raw_text="Brut conservé", status="FINAL_ASR", revision=1, worker_revision=1)
            db.add(row)
            await db.commit()
            utterance_id = row.id
        path = f"/api/v1/sessions/{session_id}/utterances/{utterance_id}/attribution-report"
        assert (await client.post(path, json={"expected_revision": 1})).status_code == 403
        assert (await guest.post(path, json={"expected_revision": 2})).status_code == 409
        assert (await guest.post(path, json={"expected_revision": 1, "text": "interdit"})).status_code == 422
        response = await guest.post(path, json={"expected_revision": 1})
        assert response.status_code == 200
        projection = response.json()
        assert projection["person_id"] is None and projection["character_id"] is None
        assert projection["needs_review"] and projection["text"] == "Texte conservé"
        assert projection["revision"] == 2
        assert (await guest.post(path, json={"expected_revision": 2})).status_code == 403
        payload = {"session_id": session_id, "utterance_id": utterance_id, "person_id": person_id,
                   "start_ms": 0, "end_ms": 1000, "revision": 2, "text": "Révision tardive",
                   "event_type": "utterance.final", "idempotency_key": "late-after-participant-report"}
        headers = {"Authorization": "Bearer " + app.state.config.service_secret}
        assert (await client.post("/internal/worker-events", json=payload, headers=headers)).status_code == 200
        snapshot = (await guest.get(f"/api/v1/sessions/{session_id}/snapshot")).json()
        assert snapshot["utterances"][0]["person_id"] is None
        assert snapshot["utterances"][0]["text"] == "Texte conservé"
        async with app.state.db.sessions() as db:
            audit = await db.scalar(select(m.UtteranceRevision).where(m.UtteranceRevision.utterance_id == utterance_id,
                                                                     m.UtteranceRevision.source_type == "participant_report"))
            assert audit.metadata_json["editor_person_id"] == person_id
            assert audit.metadata_json["previous"]["person_id"] == person_id
        correction = await client.patch(f"/api/v1/sessions/{session_id}/utterances/{utterance_id}", json={
            "expected_revision": snapshot["utterances"][0]["revision"], "text": "Correction MJ", "category": "OUT_OF_CHARACTER",
        })
        assert correction.status_code == 200 and not correction.json()["needs_review"]


async def test_participant_cannot_dispute_partial_or_other_session(client, app):
    _, session_id = await lobby(client)
    person_id = (await client.get("/api/v1/me")).json()["person"]["id"]
    async with app.state.db.sessions() as db:
        row = m.Utterance(session_id=session_id, person_id=person_id, start_ms=0, end_ms=100,
                          text="provisoire", status="PARTIAL", revision=1)
        db.add(row)
        await db.commit()
        utterance_id = row.id
    path = f"/api/v1/sessions/{session_id}/utterances/{utterance_id}/attribution-report"
    assert (await client.post(path, json={"expected_revision": 1})).status_code == 409
    assert (await client.post(path.replace(utterance_id, str(uuid4())), json={"expected_revision": 1})).status_code == 404


async def enrolled_profile(client, register_user=True):
    if register_user:
        await register(client)
    await client.post("/api/v1/consents", json={"scope": "voiceprint", "granted": True})
    attempt = (await client.post("/api/v1/voice-profiles/enroll/start", json={})).json()["attempt_id"]
    for _ in range(3):
        assert (await client.post(f"/api/v1/voice-profiles/enroll/{attempt}/takes", content=b"\1\0" * 160000)).status_code == 200
    response = await client.post("/api/v1/voice-profiles/enroll/complete", json={"attempt_id": attempt})
    assert response.status_code == 201
    return response.json()["id"]


async def test_personal_voice_probe_is_private_bounded_and_never_stores_test_audio(client, app):
    profile_id = await enrolled_profile(client)
    calls = []
    async def probe(pcm, candidate):
        calls.append(len(pcm))
        assert candidate["person_id"] == (await client.get("/api/v1/me")).json()["person"]["id"]
        assert candidate["embeddings"] == [[1.0, 0.0], [0.99, 0.01]]
        return {"status": "matched", "mode": "demo", "model_id": "test-fixture", "score": 0.98,
                "speech_seconds": 2.9, "quality": {"rms": 0.04}}
    app.state.gpu.probe_voice = probe
    path = f"/api/v1/voice-profiles/{profile_id}/test"
    assert (await client.post(path, content=b"\0" * 20)).status_code == 422
    assert (await client.post(path, content=b"\0" * 320002)).status_code == 413
    async with Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") as stranger:
        await register(stranger, email="other@example.org")
        assert (await stranger.post(path, content=b"\0" * 96000)).status_code == 404
    assert calls == []
    response = await client.post(path, content=b"\1\0" * 48000)
    assert response.status_code == 200
    assert response.json()["status"] == "matched" and "embeddings" not in response.json()
    async with app.state.db.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(m.VoiceSample)) == 0
        assert await db.scalar(select(func.count()).select_from(m.EnrollmentAttempt)) == 0
    assert calls == [96000]
    await client.post("/api/v1/consents", json={"scope": "voiceprint", "granted": False})
    assert (await client.post(path, content=b"\0" * 96000)).status_code == 404
    assert len(calls) == 1


async def test_voice_probe_withdrawal_during_inference_discards_result(client, app):
    profile_id = await enrolled_profile(client)
    started, release = asyncio.Event(), asyncio.Event()
    async def probe(pcm, candidate):
        started.set()
        await release.wait()
        return {"status": "matched", "mode": "demo", "model_id": "test-fixture", "score": 0.99,
                "speech_seconds": 3, "quality": {}}
    app.state.gpu.probe_voice = probe
    task = asyncio.create_task(client.post(f"/api/v1/voice-profiles/{profile_id}/test", content=b"\0" * 96000))
    await asyncio.wait_for(started.wait(), 5)
    try:
        assert (await client.post("/api/v1/consents", json={"scope": "voiceprint", "granted": False})).status_code == 200
    finally:
        release.set()
    assert (await task).status_code == 410


@pytest.mark.parametrize("expected", ["matched", "unknown", "mixed_speech", "insufficient_speech", "insufficient_quality"])
async def test_voice_probe_never_extracts_biometrics_for_rejected_audio(expected):
    extracted = []
    audio = np.concatenate([0.1 * np.sin(np.arange(48000) * 0.2), np.zeros(16000)])
    if expected == "insufficient_quality":
        audio[:] = 1
    probabilities = np.zeros((100, 2))
    probabilities[:, 0] = 1
    if expected == "mixed_speech":
        probabilities[:, 1] = 1
    def extract(samples):
        extracted.append(len(samples))
        return np.array([1.0, 0.0])
    engine = SimpleNamespace(
        config=WorkerSettings(app_mode="test", service_secret="s" * 40, asr_backend="mock", diar_backend="mock", embedding_backend="mock"),
        vad_factory=lambda: SimpleNamespace(probability=lambda block: 0 if expected == "insufficient_speech" else 1),
        diar=SimpleNamespace(open=lambda: SimpleNamespace(feed=lambda pcm, final: [SimpleNamespace(probabilities=probabilities)])),
        embedding=SimpleNamespace(model_id="fixture", extract=extract),
    )
    result = await probe_voice(engine, (audio * 32767).astype("<i2").tobytes(), {
        "person_id": str(uuid4()), "embeddings": [[0.0, 1.0]] if expected == "unknown" else [[1.0, 0.0]],
    })
    assert result["status"] == expected
    assert bool(extracted) == (expected in {"matched", "unknown"})
    assert "embeddings" not in result and "person_id" not in result


async def test_capture_withdrawal_removes_global_candidates_and_rejects_late_biometric_attribution(client, app):
    _, session_id = await lobby(client)
    profile_id = await enrolled_profile(client, register_user=False)
    person_id = (await client.get("/api/v1/me")).json()["person"]["id"]
    ws = SimpleNamespace(app=app, headers={})
    assert (await worker_hello(ws, session_id, str(uuid4()), None))["candidates"] == []
    await prepare(client, session_id)
    await client.post(f"/api/v1/sessions/{session_id}/start")
    assert len((await worker_hello(ws, session_id, str(uuid4()), None))["candidates"]) == 1
    controls = []
    async def control(payload):
        controls.append(dict(payload))
        return {"revoked": True, "refreshed": True}
    app.state.gpu.control = control
    assert (await client.post("/api/v1/consents", json={"scope": "capture", "granted": False})).status_code == 200
    assert (await worker_hello(ws, session_id, str(uuid4()), None))["candidates"] == []
    assert (await client.get("/api/v1/voice-profiles/me")).json()[0]["id"] == profile_id
    await dispatch_commands(app)
    assert any(command["action"] == "revoke_person" and command["person_id"] == person_id for command in controls)
    assert all(command.get("candidate") is None for command in controls if command["action"] == "refresh_person")
    payload = {"session_id": session_id, "utterance_id": str(uuid4()), "person_id": person_id,
               "start_ms": 0, "end_ms": 1000, "revision": 1, "text": "Pas de nouvelle attribution biométrique",
               "event_type": "utterance.final", "idempotency_key": "after-capture-consent-withdrawal"}
    headers = {"Authorization": "Bearer " + app.state.config.service_secret}
    response = await client.post("/internal/worker-events", json=payload, headers=headers)
    assert response.status_code == 200
    row = (await client.get(f"/api/v1/sessions/{session_id}/snapshot")).json()["utterances"][0]
    assert row["person_id"] is None and row["needs_review"]
    controls.clear()
    await client.post("/api/v1/consents", json={"scope": "capture", "granted": True})
    await dispatch_commands(app)
    assert any(command.get("candidate", {}).get("person_id") == person_id for command in controls if command.get("candidate"))
    assert len((await worker_hello(ws, session_id, str(uuid4()), None))["candidates"]) == 1
