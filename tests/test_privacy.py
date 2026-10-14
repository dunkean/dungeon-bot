import asyncio
import base64
import json
from datetime import timedelta
from uuid import uuid4

import httpx
from conftest import Browser, lobby, prepare, register
from cryptography.fernet import Fernet
from dungeonbot import models as m
from dungeonbot.privacy import dispatch_commands
from dungeonbot_worker.config import WorkerSettings
from dungeonbot_worker.events import EventDelivery
from sqlalchemy import func, select
from test_worker_pipeline import engine, hello


async def test_owned_campaign_requires_transfer_before_account_erasure(client, app):
    campaign, _ = await lobby(client)
    async with Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") as other:
        await register(other, "heir@example.org", "Successeur")
        target = (await other.get("/api/v1/me")).json()["user_id"]
        await client.put(f"/api/v1/campaigns/{campaign}/members", json={"email": "heir@example.org"})
        body = {"confirmation": "SUPPRIMER", "password": "Secret-passphrase-123"}
        assert (await client.request("DELETE", "/api/v1/me", json=body)).status_code == 409
        path = f"/api/v1/campaigns/{campaign}/transfer"
        assert (await other.post(path, json={"new_owner_user_id": target})).status_code == 403
        assert (await client.post(path, json={"new_owner_user_id": target})).status_code == 200
        assert (await client.request("DELETE", "/api/v1/me", json=body)).status_code == 204
        assert (await client.get("/api/v1/me")).status_code == 401
        assert (await other.get(f"/api/v1/campaigns/{campaign}")).json()["role"] == "owner"


async def test_personal_erasure_removes_shared_derivatives_and_blocks_late_replay(client, app):
    _, session = await lobby(client)
    shared = await prepare(client, session)
    state = (await client.get(f"/api/v1/sessions/{session}")).json()
    gm_person = (await client.get("/api/v1/me")).json()["person"]["id"]
    async with Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") as guest:
        invitation = (await client.post(f"/api/v1/sessions/{session}/invite", json={})).json()["token"]
        await guest.post("/api/v1/invitations/redeem", json={"token": invitation, "display_name": "Identité à effacer"})
        me = (await guest.get("/api/v1/me")).json()
        person = me["person"]["id"]
        await guest.post("/api/v1/consents", json={"scope": "capture", "granted": True})
        state_guest = (await guest.get(f"/api/v1/sessions/{session}")).json()
        await client.post(f"/api/v1/sessions/{session}/devices", json={
            "device_id": shared, "name": "Micro partagé", "participant_ids": [state["own_participant_id"], state_guest["own_participant_id"]],
        })
        await client.patch(f"/api/v1/sessions/{session}/devices/{shared}", json={"status": "READY"})
        await client.post(f"/api/v1/sessions/{session}/start")
        utterance = str(uuid4())
        payload = {"session_id": session, "event_type": "utterance.final", "utterance_id": utterance,
            "idempotency_key": "privacy:initial:1", "text": "Texte privé à effacer",
            "sources": [{"stream_id": shared, "source_start_sample": 0, "source_end_sample": 16000}]}
        service = {"Authorization": "Bearer " + app.state.config.service_secret}
        assert (await client.post("/internal/worker-events", json=payload, headers=service)).status_code == 200
        async with app.state.db.sessions() as db:
            db.add(m.Utterance(session_id=session, start_ms=2000, end_ms=3000, person_id=gm_person, text="Autre fragment conservé", raw_text="Autre fragment conservé"))
            consent = m.Consent(person_id=person, scope="voiceprint", legal_text_hash="a" * 64)
            db.add(consent)
            await db.flush()
            profile = m.VoiceProfile(person_id=person, consent_id=consent.id, model_id="privacy-fixture", embedding_ciphertext=Fernet(app.state.config.voice_encryption_key.encode()).encrypt(b"[[1,0]]"))
            db.add(profile)
            await db.flush()
            db.add(m.VoiceSample(profile_id=profile.id, duration_ms=1000, audio_ciphertext=Fernet(app.state.config.voice_encryption_key.encode()).encrypt(b"\x05\0" * 16000), retention_until=m.now() + timedelta(hours=1)))
            await db.commit()
        preview = (await guest.get("/api/v1/me/deletion-preview")).json()
        assert preview["affected_utterances"] == 1 and preview["affected_microphones"] == 1
        exported = (await guest.get("/api/v1/me/export")).json()
        assert exported["voice_profiles"][0]["embeddings"] == [[1, 0]]
        assert base64.b64decode(exported["voice_profiles"][0]["reference_samples"][0]["pcm_base64"]) == b"\x05\0" * 16000
        assert "password_hash" not in json.dumps(exported)
        assert "Autre fragment" not in json.dumps(exported)
        deleted = await guest.request("DELETE", "/api/v1/me", json={"confirmation": "SUPPRIMER"})
        assert deleted.status_code == 204, deleted.text
        assert (await guest.get("/api/v1/me")).status_code == 401
        remaining = (await client.get(f"/api/v1/sessions/{session}/snapshot")).json()["utterances"]
        assert [row["text"] for row in remaining] == ["Autre fragment conservé"]
        for key in ("privacy:initial:1", "privacy:late:new-key"):
            payload["idempotency_key"] = key
            ack = (await client.post("/internal/worker-events", json=payload, headers=service)).json()
            assert ack["disposition"] == "erased" and ack["session_seq"] is None
        async with app.state.db.sessions() as db:
            assert await db.get(m.Person, person) is None
            assert await db.get(m.CaptureDevice, shared) is None
            assert await db.scalar(select(func.count()).select_from(m.VoiceProfile)) == 0
            assert await db.scalar(select(func.count()).select_from(m.VoiceSample)) == 0
            assert await db.scalar(select(func.count()).select_from(m.UtteranceRevision)) == 0
            events = list((await db.scalars(select(m.SessionEvent))).all())
            assert "Texte privé à effacer" not in json.dumps([row.payload_json for row in events])
            assert "Identité à effacer" not in json.dumps([row.payload_json for row in events])
            assert person not in json.dumps([row.payload_json for row in events])
        async def offline(_):
            raise httpx.ConnectError("test unavailable")
        app.state.gpu.control = offline
        await dispatch_commands(app)
        async with app.state.db.sessions() as db:
            command = await db.scalar(select(m.WorkerCommand))
            assert command.attempts == 1 and command.last_failure == "ConnectError"
        async def acknowledge(_):
            return {"erased": True}
        app.state.gpu.control = acknowledge
        await dispatch_commands(app)
        async with app.state.db.sessions() as db:
            assert await db.scalar(select(func.count()).select_from(m.WorkerCommand)) == 0


async def test_deleted_session_ack_discards_spool_without_discarding_unknown_sessions(client, app):
    _, session = await lobby(client)
    assert (await client.delete(f"/api/v1/sessions/{session}")).status_code == 204
    headers = {"Authorization": "Bearer " + app.state.config.service_secret}
    body = {"session_id": session, "event_type": "audio.gap", "idempotency_key": "privacy:deleted:1"}
    ack = await client.post("/internal/worker-events", json=body, headers=headers)
    assert ack.json()["disposition"] == "erased"
    body["session_id"] = str(uuid4())
    assert (await client.post("/internal/worker-events", json=body, headers=headers)).status_code == 404


async def test_worker_erasure_removes_spool_and_blocks_new_cached_events(tmp_path):
    config = WorkerSettings(app_mode="test", worker_event_key=Fernet.generate_key().decode(), event_spool_dir=str(tmp_path), vm_url="http://127.0.0.1:1", llm_provider="disabled")
    delivery = EventDelivery(config)
    session, other = str(uuid4()), str(uuid4())
    erased = {"session_id": session, "event_type": "audio.gap", "idempotency_key": "privacy:spool:1"}
    await delivery.publish(erased)
    await delivery.publish({**erased, "session_id": other, "idempotency_key": "privacy:spool:other"})
    await delivery.erase(session_ids=[session])
    assert delivery.inflight == 1 and delivery.queue.qsize() == 1
    assert len(list(tmp_path.glob("*.event"))) == 1
    await delivery.publish({**erased, "idempotency_key": "privacy:spool:new"})
    assert delivery.inflight == 1
    await delivery.close()
    restarted = EventDelivery(config)
    await restarted.start()
    assert restarted.inflight == 1
    await restarted.close()


async def test_authenticated_erasure_ack_is_terminal_even_without_session_sequence(tmp_path):
    config = WorkerSettings(app_mode="test", worker_event_key=Fernet.generate_key().decode(), event_spool_dir=str(tmp_path), vm_url="http://127.0.0.1:1", llm_provider="disabled")
    delivery = EventDelivery(config)
    await delivery.http.aclose()
    delivery.http = httpx.AsyncClient(base_url="http://test", transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"ack": json.loads(request.content)["idempotency_key"], "disposition": "erased", "session_seq": None})))
    await delivery.start()
    await delivery.publish({"session_id": str(uuid4()), "event_type": "audio.gap", "idempotency_key": "privacy:terminal:1"})
    await delivery.drain(2)
    assert delivery.inflight == 0 and delivery.discarded == 1 and delivery.acknowledged == 0
    assert not list(tmp_path.glob("*.event"))
    await delivery.close()


async def test_pipeline_erasure_aborts_live_audio_without_another_final_hypothesis():
    pipeline = await engine()
    stream = await pipeline.open(hello())
    from dungeonbot_worker.pipeline import Turn
    turn = Turn(str(uuid4()), 0, 0, 320)
    turn.audio.extend(b"\0" * 640)
    stream.turns[0] = turn
    await pipeline.erase(stream_ids=[stream.stream_id])
    assert stream.closed and stream.erased and not stream.turns and stream.diar is None
    assert stream.stream_id not in pipeline.streams
    from dungeonbot_worker.adapters.base import ASRUpdate
    await stream.callback(turn, ASRUpdate("stale erased words", True, "test-fixture"))
    assert not pipeline.delivery.events
    await pipeline.classifier.close()


async def test_consent_withdrawal_during_gpu_enrollment_cannot_resurrect_profile(client, app):
    await register(client)
    await client.post("/api/v1/consents", json={"scope": "voiceprint", "granted": True})
    attempt = (await client.post("/api/v1/voice-profiles/enroll/start", json={})).json()["attempt_id"]
    assert (await client.post(f"/api/v1/voice-profiles/enroll/{attempt}/takes", content=b"\0" * 640000)).status_code == 200
    started, release = asyncio.Event(), asyncio.Event()
    original = app.state.gpu.enroll
    async def delayed(pcm, person):
        started.set()
        await release.wait()
        return await original(pcm, person)
    app.state.gpu.enroll = delayed
    pending = asyncio.create_task(client.post("/api/v1/voice-profiles/enroll/complete", json={"attempt_id": attempt}))
    try:
        await asyncio.wait_for(started.wait(), 3)
        withdrawal = await client.post("/api/v1/consents", json={"scope": "voiceprint", "granted": False})
        assert withdrawal.status_code == 200
        release.set()
        result = await asyncio.wait_for(pending, 3)
        assert result.status_code in {404, 410}
        assert (await client.get("/api/v1/voice-profiles/me")).json() == []
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def test_voice_reference_refresh_is_scoped_to_current_sessions():
    pipeline = await engine()
    person = str(uuid4())
    current, unrelated = await pipeline.open(hello()), await pipeline.open(hello())
    candidate = {"person_id": person, "model_id": "test-fixture", "embeddings": [[0, 1]]}
    pipeline.refresh_person(person, candidate, [current.session_id])
    pipeline.refresh_person(person, candidate, [current.session_id])
    assert current.candidates == [candidate] and unrelated.candidates == []
    pipeline.refresh_person(person, None, [])
    assert current.candidates == []
    await current.abort()
    await unrelated.abort()
    await pipeline.classifier.close()


async def test_inflight_classification_is_cancelled_when_audio_is_erased():
    from dungeonbot_worker.adapters.base import ASRUpdate
    from dungeonbot_worker.pipeline import Turn
    pipeline = await engine()
    stream = await pipeline.open(hello())
    started = asyncio.Event()
    async def slow(*args):
        started.set()
        await asyncio.Event().wait()
    pipeline.classifier.classify = slow
    turn = Turn(str(uuid4()), 0, 0, 320, speech_samples=320)
    turn.audio.extend(b"\x05\0" * 320)
    await stream.callback(turn, ASRUpdate("synthetic fixture words", True, "test-fixture"))
    await asyncio.wait_for(started.wait(), 2)
    await pipeline.erase(stream_ids=[stream.stream_id])
    assert not pipeline.tasks and not pipeline.task_devices
    assert not any(event["event_type"] == "utterance.classification" for event in pipeline.delivery.events)
    assert not pipeline.fusions
    await pipeline.classifier.close()


async def test_personal_export_cannot_bypass_reference_audio_expiration(client, app):
    await register(client)
    person = (await client.get("/api/v1/me")).json()["person"]["id"]
    async with app.state.db.sessions() as db:
        consent = m.Consent(person_id=person, scope="voiceprint", legal_text_hash="a" * 64)
        db.add(consent)
        await db.flush()
        encryption = Fernet(app.state.config.voice_encryption_key.encode())
        profile = m.VoiceProfile(person_id=person, consent_id=consent.id, model_id="privacy-fixture", embedding_ciphertext=encryption.encrypt(b"[[1,0]]"))
        db.add(profile)
        await db.flush()
        sample = m.VoiceSample(profile_id=profile.id, duration_ms=1000, audio_ciphertext=encryption.encrypt(b"expired private sample"), retention_until=m.now() - timedelta(hours=1))
        db.add(sample)
        await db.commit()
        sample_id = sample.id
    assert (await client.get(f"/api/v1/voice-samples/{sample_id}")).status_code == 404
    exported = (await client.get("/api/v1/me/export")).json()
    assert exported["voice_profiles"][0]["reference_samples"] == []
