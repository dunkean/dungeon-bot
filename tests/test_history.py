
from uuid import uuid4

import pytest
from conftest import Browser, lobby, prepare, register
from dungeonbot import models as m
from dungeonbot.domain import append_event
from dungeonbot.exports import export_chunks
from dungeonbot.privacy import erase_person
from dungeonbot.routes import session_json
from dungeonbot.security import Principal, digest
from sqlalchemy import event, select, update


async def actor_for(app, client):
    async with app.state.db.sessions() as db:
        auth = await db.scalar(select(m.AuthSession).where(m.AuthSession.token_hash == digest(client.cookies["db_session"])))
        return Principal(auth, await db.get(m.Person, auth.person_id), await db.get(m.User, auth.user_id))


async def seed_export(app, session_id, device_id, count, words=100):
    async with app.state.db.sessions() as db:
        for index in range(count):
            identifier = str(uuid4())
            db.add(m.Utterance(id=identifier, session_id=session_id, start_ms=index * 1000, end_ms=index * 1000 + 900,
                               text=f"Chronique {index} " + "parole " * words, raw_text=f"Brut {index}", status="FINAL_ASR"))
            db.add(m.UtteranceSource(utterance_id=identifier, stream_id=device_id,
                                     source_start_sample=index * 16000, source_end_sample=index * 16000 + 14400))
            db.add(m.UtteranceRevision(utterance_id=identifier, revision_index=1, text=f"Brut {index}", source_type="asr"))
        await db.commit()


async def test_exports_include_all_pages_with_bulk_provenance_and_verified_hash(client, app):
    import hashlib
    _, session_id = await lobby(client)
    device_id = await prepare(client, session_id)
    await seed_export(app, session_id, device_id, 1201)
    source_queries = []
    def observed(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().startswith("SELECT") and "utterance_sources" in statement:
            source_queries.append(statement)
    event.listen(app.state.db.engine.sync_engine, "before_cursor_execute", observed)
    try:
        response = await client.get(f"/api/v1/sessions/{session_id}/export")
    finally:
        event.remove(app.state.db.engine.sync_engine, "before_cursor_execute", observed)
    assert response.status_code == 200
    data = response.json()
    assert len(data["utterances"]) == len(data["revisions"]) == 1201
    assert len(source_queries) == 13
    assert all(len(row["sources"]) == 1 for row in data["utterances"])
    assert response.headers["x-accel-buffering"] == "no"
    async with app.state.db.sessions() as db:
        exported = await db.scalar(select(m.Export).where(m.Export.session_id == session_id))
        assert exported.content_hash == hashlib.sha256(response.content).hexdigest()
    for format in ["md", "txt"]:
        response = await client.get(f"/api/v1/sessions/{session_id}/export?format={format}")
        assert response.status_code == 200 and "Chronique 1200" in response.text
        assert response.text.count("[1200.0s]") == 1


async def test_export_is_a_coherent_snapshot_while_live_edits_continue(client, app):
    _, session_id = await lobby(client)
    device_id = await prepare(client, session_id)
    await seed_export(app, session_id, device_id, 1)
    iterator = export_chunks(app, session_id, await actor_for(app, client), "json", session_json)
    beginning = await anext(iterator)
    async with app.state.db.sessions() as db:
        await db.execute(update(m.Utterance).where(m.Utterance.session_id == session_id).values(text="Texte plus récent"))
        await append_event(db, session_id, "device.quality", {"status": "READY"}, "concurrent:export:fixture")
        await db.commit()
    import json
    data = json.loads(beginning + b"".join([chunk async for chunk in iterator]))
    assert data["utterances"][0]["text"].startswith("Chronique 0 ")
    assert all(row["session_seq"] <= data["session"]["last_seq"] for row in data["events"])
    async with app.state.db.sessions() as db:
        exported = await db.scalar(select(m.Export).where(m.Export.session_id == session_id))
        assert exported.snapshot_seq == data["session"]["last_seq"]


async def test_person_erasure_aborts_an_existing_export_without_a_completion_record(client, app):
    _, session_id = await lobby(client)
    device_id = await prepare(client, session_id)
    await seed_export(app, session_id, device_id, 1)
    async with app.state.db.sessions() as db:
        person = m.Person(display_name="Invité à effacer", is_ephemeral=True, owner_session_id=session_id)
        db.add(person)
        await db.flush()
        participant = m.SessionParticipant(session_id=session_id, person_id=person.id, role="guest")
        db.add(participant)
        await db.flush()
        db.add(m.CaptureDevicePerson(device_id=device_id, participant_id=participant.id))
        person_id = person.id
        await db.commit()
    iterator = export_chunks(app, session_id, await actor_for(app, client), "json", session_json)
    await anext(iterator)
    async with app.state.db.sessions() as db:
        await erase_person(db, person_id)
        await db.commit()
    with pytest.raises(RuntimeError, match="Export interrupted"):
        await anext(iterator)
    await iterator.aclose()
    async with app.state.db.sessions() as db:
        assert await db.scalar(select(m.Export.id).where(m.Export.session_id == session_id)) is None
        assert await db.scalar(select(m.Utterance.id).where(m.Utterance.session_id == session_id)) is None


async def test_http_export_sends_large_history_with_bounded_memory_and_releases_slot(client, app):
    import asyncio
    import hashlib
    import tracemalloc
    _, session_id = await lobby(client)
    device_id = await prepare(client, session_id)
    await seed_export(app, session_id, device_id, 1201, words=1000)
    path = f"/api/v1/sessions/{session_id}/export"
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
             "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"format=json",
             "root_path": "", "server": ("test", 80), "client": ("127.0.0.1", 2345),
             "headers": [(b"cookie", ("db_session=" + client.cookies["db_session"]).encode())]}
    checksum, total, frames, maximum = hashlib.sha256(), 0, 0, 0
    sent_request = False
    async def receive():
        nonlocal sent_request
        if not sent_request:
            sent_request = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Future()
    async def send(message):
        nonlocal total, frames, maximum
        if message["type"] == "http.response.start":
            assert message["status"] == 200
        elif message["type"] == "http.response.body":
            data = message.get("body", b"")
            checksum.update(data)
            total += len(data)
            frames += bool(data)
            maximum = max(maximum, len(data))
    tracemalloc.start()
    try:
        await app(scope, receive, send)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert total > 8_000_000 and frames > 1200 and maximum <= 65536
    assert peak < 8_000_000, f"Export retained too much material: {peak} bytes"
    assert app.state.export_slots._value == 2
    async with app.state.db.sessions() as db:
        exported = await db.scalar(select(m.Export).where(m.Export.session_id == session_id))
        assert exported.content_hash == checksum.hexdigest()


async def test_request_audit_correlates_responses_without_query_body_or_secret(client, app, monkeypatch):
    import json

    from dungeonbot.request_audit import logger
    _, session_id = await lobby(client)
    records = []
    monkeypatch.setattr(logger, "info", lambda message: records.append(json.loads(message)))
    response = await client.get(f"/api/v1/sessions/{session_id}/snapshot", params={"q": "Phrase privée sensible"},
                                headers={"X-Request-ID": "untrusted-client-secret"})
    record = records[-1]
    assert record["request_id"] == response.headers["x-request-id"]
    assert record["route"] == "/api/v1/sessions/{session_id}/snapshot"
    assert "Phrase privée sensible" not in json.dumps(records) and "untrusted-client-secret" not in json.dumps(records)
    rejected = await client.post("/api/v1/auth/login", headers={"Origin": "http://other"},
                                 json={"password": "password-must-never-appear", "email": "sensitive@example.org"})
    assert rejected.status_code == 403
    assert records[-1]["request_id"] == rejected.headers["x-request-id"]
    assert "password-must-never-appear" not in json.dumps(records) and "sensitive@example.org" not in json.dumps(records)


async def test_audio_history_is_paged_private_and_purge_disables_late_retention(client, app):
    from datetime import timedelta

    from cryptography.fernet import Fernet
    _, session_id = await lobby(client)
    device = await prepare(client, session_id)
    encryption = Fernet(app.state.config.voice_encryption_key.encode())
    async with app.state.db.sessions() as db:
        session = await db.get(m.Session, session_id)
        session.settings_json = {**session.settings_json, "retain_audio": True}
        for index in range(4):
            db.add(m.RetainedAudio(session_id=session_id, device_id=device, start_sample=index * 320,
                end_sample=(index + 1) * 320, start_ms=index // 2, end_ms=index // 2 + 20,
                audio_ciphertext=encryption.encrypt(b"\0" * 640), retention_until=m.now() + timedelta(days=1 if index < 3 else -1)))
        await db.commit()
    base = f"/api/v1/sessions/{session_id}/retained-audio"
    page = (await client.get(base, params={"limit": 2})).json()
    assert len(page) == 2 and page[0]["expires_at"].endswith("+00:00")
    next_page = (await client.get(base, params={"limit": 2, "after_ms": page[-1]["start_ms"], "after_id": page[-1]["id"]})).json()
    assert len(next_page) == 1 and next_page[0]["id"] not in [row["id"] for row in page]
    assert (await client.get(base, params={"after_ms": 0})).status_code == 422
    async with Browser(transport=client._transport, base_url="http://test") as stranger:
        await register(stranger, "outsider-audio@example.org")
        assert (await stranger.get(base)).status_code == 404
        assert (await stranger.get(base + "/" + page[0]["id"])).status_code == 404
    assert (await client.get(base + "/" + page[0]["id"])).content == b"\0" * 640
    assert (await client.delete(base)).status_code == 204
    assert (await client.get(base)).json() == []
    state = (await client.get(f"/api/v1/sessions/{session_id}")).json()
    assert not state["settings"]["retain_audio"]
    assert (await client.get(base + "/" + page[0]["id"])).status_code == 404


async def test_unexpected_error_keeps_request_reference_and_hides_private_message(app):
    import httpx
    @app.get("/api/v1/test-failure")
    async def failure():
        raise RuntimeError("PRIVATE_PAYLOAD_MUST_NOT_APPEAR")
    async with Browser(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as browser:
        response = await browser.get("/api/v1/test-failure")
    assert response.status_code == 500
    assert response.json()["request_id"] == response.headers["x-request-id"]
    assert "PRIVATE_PAYLOAD_MUST_NOT_APPEAR" not in response.text


async def test_search_spans_all_history_and_keeps_literal_wildcards(client, app):
    _, session_id = await lobby(client)
    person = (await client.get("/api/v1/me")).json()["person"]["id"]
    async with app.state.db.sessions() as db:
        for index in range(1100):
            db.add(m.Utterance(session_id=session_id, start_ms=float(index // 2), end_ms=float(index // 2 + 1),
                               text="Une ÉGLISE à 100%_secret" if index < 3 else "Le couloir",
                               raw_text="Ancienne serrure" if index < 3 else "Le couloir",
                               category="RULES_MECHANICS" if index < 3 else "UNKNOWN",
                               person_id=person if index < 3 else None, status="FINAL_ASR"))
        await db.commit()
    base = f"/api/v1/sessions/{session_id}/snapshot"
    latest = (await client.get(base)).json()
    assert all(row["text"] == "Le couloir" for row in latest["utterances"])
    query = {"q": "église", "category": "RULES_MECHANICS", "person_id": person, "limit": 2}
    result = (await client.get(base, params=query)).json()
    assert result["total_visible"] == 3 and len(result["utterances"]) == 2
    cursor = result["older_cursor"]
    earlier = (await client.get(base, params={**query, "before_ms": cursor["start_ms"], "before_id": cursor["utterance_id"]})).json()
    assert len(earlier["utterances"]) == 1
    assert set(row["utterance_id"] for row in result["utterances"]).isdisjoint(row["utterance_id"] for row in earlier["utterances"])
    assert (await client.get(base, params={"q": "100%_secret"})).json()["total_visible"] == 3
    assert (await client.get(base, params={"q": "100%_fake"})).json()["total_visible"] == 0
    assert (await client.get(base, params={"q": "serrure"})).json()["total_visible"] == 3
    assert (await client.get(base, params={"unknown_person": "true"})).json()["total_visible"] == 1097
    assert (await client.get(base, params={"unknown_person": "true", "person_id": person})).status_code == 422
    assert (await client.get(base, params={"category": "invented"})).status_code == 422
    async with Browser(transport=client._transport, base_url="http://test") as stranger:
        assert (await stranger.get(base, params={"q": "serrure"})).status_code == 401


@pytest.mark.parametrize("mode", ["test", "demo", "mock", None])
async def test_production_requires_explicit_worker_mode_for_ready_start_and_enrollment(client, app, mode):
    _, session_id = await lobby(client)
    await prepare(client, session_id)
    await client.post("/api/v1/consents", json={"scope": "voiceprint", "granted": True})
    attempt = (await client.post("/api/v1/voice-profiles/enroll/start", json={})).json()["attempt_id"]
    await client.post(f"/api/v1/voice-profiles/enroll/{attempt}/takes", content=b"\0" * 640000)
    original_enroll = app.state.gpu.enroll
    async def health():
        return {"ready": True, "mode": mode}
    async def enroll(pcm, person_id):
        return {**await original_enroll(pcm, person_id), "mode": mode}
    app.state.gpu.health, app.state.gpu.enroll = health, enroll
    app.state.config.app_mode = "production"
    assert (await client.get("/health/ready")).status_code == 503
    assert (await client.post(f"/api/v1/sessions/{session_id}/start")).status_code == 503
    assert (await client.post("/api/v1/voice-profiles/enroll/complete", json={"attempt_id": attempt})).status_code == 503
    async with app.state.db.sessions() as db:
        assert (await db.get(m.Session, session_id)).status == "READY"
        assert await db.scalar(select(m.VoiceProfile.id)) is None
