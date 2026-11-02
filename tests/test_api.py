import json
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from conftest import Browser, lobby, prepare, register
from cryptography.fernet import Fernet
from dungeonbot import models as m
from dungeonbot.config import Settings
from dungeonbot.domain import append_event
from dungeonbot.main import create_app
from dungeonbot.retention import purge_expired
from dungeonbot.security import digest, now
from sqlalchemy import func, select


async def test_auth_password_cookie_logout(client, app):
    assert (await client.get("/api/v1/me")).status_code == 401
    registered = await register(client)
    assert registered["person"]["display_name"] == "MJ"
    assert next(c for c in client.cookies.jar if c.name == "db_session").has_nonstandard_attr("HttpOnly")
    async with app.state.db.sessions() as db:
        user = await db.get(m.User, registered["user_id"])
        assert user.password_hash.startswith("$argon2id$")
        assert user.password_hash != "Secret-passphrase-123"
    assert (await client.post("/api/v1/auth/logout")).status_code == 204
    assert (await client.get("/api/v1/me")).status_code == 401
    assert (
        await client.post("/api/v1/auth/login", json={"email": "mj@example.org", "password": "wrong"})
    ).status_code == 401
    assert (
        await client.post(
            "/api/v1/auth/login", json={"email": "mj@example.org", "password": "Secret-passphrase-123"}
        )
    ).status_code == 200
    assert (await client.post("/api/v1/auth/refresh")).status_code == 200
    assert (await client.get("/api/v1/me")).json()["user_id"] == registered["user_id"]


async def test_csrf_origin_and_limits(client):
    await register(client)
    assert (
        await client.post("/api/v1/campaigns", json={"name": "x"}, headers={"X-CSRF-Token": "wrong"})
    ).status_code == 403
    assert (
        await client.post("/api/v1/campaigns", json={"name": "x"}, headers={"Origin": "https://evil.test"})
    ).status_code == 403
    assert (await client.post("/api/v1/campaigns", content=b"x" * 2_000_001)).status_code == 413
    assert (await client.post("/api/v1/campaigns", json={"name": "", "secret": "evil"})).status_code == 422


async def test_validation_duplicate_registration(client):
    assert (
        await client.post(
            "/api/v1/auth/register", json={"email": "bad", "password": "weak", "display_name": "x"}
        )
    ).status_code == 422
    await register(client)
    assert (
        await client.post(
            "/api/v1/auth/register",
            json={"email": "mj@example.org", "password": "Secret-passphrase-123", "display_name": "x"},
        )
    ).status_code == 409


async def test_bruteforce_is_bounded(client):
    for _ in range(8):
        assert (
            await client.post(
                "/api/v1/auth/login", json={"email": "unknown@example.org", "password": "wrong"}
            )
        ).status_code == 401
    assert (
        await client.post("/api/v1/auth/login", json={"email": "unknown@example.org", "password": "wrong"})
    ).status_code == 429


async def test_campaign_acl_admin_no_universal_access(client, app):
    campaign_id, session_id = await lobby(client)
    async with Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") as stranger:
        outsider = await register(stranger, "stranger@example.org", "Hors campagne")
        async with app.state.db.sessions() as db:
            user = await db.get(m.User, outsider["user_id"])
            user.is_admin = True
            await db.commit()
        assert (await stranger.get(f"/api/v1/campaigns/{campaign_id}")).status_code == 404
        assert (await stranger.get(f"/api/v1/sessions/{session_id}")).status_code == 404
        assert (await stranger.post(f"/api/v1/sessions/{session_id}/start")).status_code == 404
        assert (await stranger.get(f"/api/v1/sessions/{session_id}/events")).status_code == 404
        assert (await stranger.get("/api/v1/admin/status")).status_code == 200
    assert (await client.get("/api/v1/admin/status")).status_code == 403


async def test_members_and_character_separate_identity(client, app):
    campaign_id, session_id = await lobby(client)
    async with Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") as player:
        person = await register(player, "player@example.org", "Alice")
        member = await client.put(
            f"/api/v1/campaigns/{campaign_id}/members", json={"email": "player@example.org", "role": "player"}
        )
        assert member.status_code == 200
        assert (
            await player.put(
                f"/api/v1/campaigns/{campaign_id}/members",
                json={"email": "player@example.org", "role": "co_gm"},
            )
        ).status_code == 403
        participant = await player.post(f"/api/v1/sessions/{session_id}/participants")
        assert participant.status_code == 201
        character = await player.post(f"/api/v1/campaigns/{campaign_id}/characters", json={"name": "Lyr"})
        assert character.status_code == 201
        assert character.json()["id"] != person["person"]["id"]
        assert (
            await player.patch(
                f"/api/v1/sessions/{session_id}/participants/{participant.json()['participant_id']}",
                json={"character_id": character.json()["id"]},
            )
        ).status_code == 200
        assert (await player.post(f"/api/v1/sessions/{session_id}/ready")).status_code == 403
        assert (await player.get(f"/api/v1/sessions/{session_id}/export")).status_code == 200
        assert (
            await client.delete(f"/api/v1/campaigns/{campaign_id}/members/{member.json()['id']}")
        ).status_code == 204
        assert (await player.get(f"/api/v1/sessions/{session_id}")).status_code == 404


@pytest.mark.parametrize("invalid", ["expired", "used", "revoked"])
async def test_invitation_limits(client, app, invalid):
    _, session_id = await lobby(client)
    invite = (await client.post(f"/api/v1/sessions/{session_id}/invite", json={})).json()
    async with app.state.db.sessions() as db:
        row = await db.get(m.Invitation, invite["id"])
        assert row.token_hash == digest(invite["token"])
        if invalid == "expired":
            row.expires_at = now() - timedelta(seconds=1)
        elif invalid == "used":
            row.uses = row.max_uses
        else:
            row.revoked_at = now()
        await db.commit()
    async with Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") as guest:
        assert (
            await guest.post(
                "/api/v1/invitations/redeem", json={"token": invite["token"], "display_name": "Invité"}
            )
        ).status_code == 410


async def test_short_table_invitation_admits_players_directly_with_a_shared_limit(client, app):
    _, session_id = await lobby(client)
    response = await client.post(f"/api/v1/sessions/{session_id}/invite", json={"max_uses": 2})
    assert response.status_code == 201
    invite = response.json()
    assert len(invite["token"]) == 20
    assert invite["url"] == f"http://test/j#{invite['token']}"
    assert invite["max_uses"] == 2
    for name in ("Alice", "Bob"):
        async with Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") as guest:
            joined = await guest.post("/api/v1/invitations/redeem", json={
                "token": invite["token"], "display_name": name,
            })
            assert joined.status_code == 200
            assert (await guest.get("/api/v1/me")).json()["user_id"] is None
            state = await guest.get(f"/api/v1/sessions/{session_id}")
            assert state.status_code == 200 and state.json()["can_manage"] is False
            assert not any(consent["granted"] for consent in (await guest.get("/api/v1/consents/me")).json())
    async with Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") as guest:
        assert (await guest.post("/api/v1/invitations/redeem", json={
            "token": invite["token"], "display_name": "Charlie",
        })).status_code == 410


async def test_guest_shared_device_individual_consent(client, app):
    _, session_id = await lobby(client)
    invite = (await client.post(f"/api/v1/sessions/{session_id}/invite", json={})).json()
    async with Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") as guest:
        joined = await guest.post(
            "/api/v1/invitations/redeem",
            json={"token": invite["token"], "display_name": "Bob", "character_name": "Grim"},
        )
        assert joined.status_code == 200, joined.text
        assert (await guest.get("/api/v1/me")).json()["user_id"] is None
        assert (await guest.get(f"/api/v1/sessions/{session_id}/export")).status_code == 403
        state = (await client.get(f"/api/v1/sessions/{session_id}")).json()
        device = await client.post(
            f"/api/v1/sessions/{session_id}/devices",
            json={"name": "Table", "participant_ids": [p["participant_id"] for p in state["participants"]]},
        )
        assert device.status_code == 201
        await client.post("/api/v1/consents", json={"scope": "capture", "granted": True})
        path = f"/api/v1/sessions/{session_id}/devices/{device.json()['id']}"
        assert (await client.patch(path, json={"status": "READY"})).status_code == 409
        assert (
            await client.post(
                "/api/v1/consents",
                json={"scope": "capture", "granted": True, "person_id": joined.json()["person"]["id"]},
            )
        ).status_code == 422
        await guest.post("/api/v1/consents", json={"scope": "capture", "granted": True})
        assert (await client.patch(path, json={"status": "READY"})).status_code == 200
        assert (await guest.patch(path, json={"status": "MUTED"})).status_code == 403
        await guest.post("/api/v1/consents", json={"scope": "capture", "granted": False})
        state = (await client.get(f"/api/v1/sessions/{session_id}")).json()
        assert state["devices"][0]["status"] == "SUSPENDED"
        assert (
            await client.post(
                f"/api/v1/sessions/{session_id}/tickets",
                json={"purpose": "audio", "device_id": device.json()["id"]},
            )
        ).status_code == 409


async def test_state_machine_health_and_stop(client, app):
    _, session_id = await lobby(client)
    prefix = f"/api/v1/sessions/{session_id}"
    assert (await client.post(prefix + "/start")).status_code == 409
    await prepare(client, session_id)
    app.state.gpu.available = False
    assert (await client.post(prefix + "/start")).status_code == 503
    assert (await client.get("/health/ready")).status_code == 503
    app.state.gpu.available = True
    assert (await client.post(prefix + "/start")).json()["status"] == "LIVE"
    assert (await client.post(prefix + "/pause")).json()["status"] == "PAUSED"
    assert (await client.post(prefix + "/pause")).status_code == 409
    assert (await client.post(prefix + "/resume")).json()["status"] == "LIVE"
    assert (await client.patch(prefix, json={"title": "change"})).status_code == 409
    assert (await client.delete(prefix)).status_code == 409
    assert (await client.post(prefix + "/stop")).json()["status"] == "ENDED"
    assert (await client.post(prefix + "/resume")).status_code == 409
    events = (await client.get(prefix + "/events")).json()
    assert "session.stopping" in [e["event_type"] for e in events]
    assert "session.ended" in [e["event_type"] for e in events]
    assert (await client.delete(prefix)).status_code == 204


async def test_ledger_idempotency_and_human_precedence(client, app):
    _, session_id = await lobby(client)
    device_id = await prepare(client, session_id)
    assert (await client.post(f"/api/v1/sessions/{session_id}/start")).status_code == 200
    utterance_id = str(uuid4())
    payload = {
        "session_id": session_id,
        "event_type": "utterance.partial",
        "idempotency_key": "test:partial:1",
        "utterance_id": utterance_id,
        "text": "Je tente",
        "revision": 1,
        "start_ms": 10,
        "end_ms": 2000,
        "model_id": "test",
        "sources": [{"stream_id": device_id, "source_start_sample": 0, "source_end_sample": 32000}],
    }
    service_headers = {"Authorization": "Bearer " + app.state.config.service_secret}
    response = await client.post("/internal/worker-events", json=payload, headers=service_headers)
    assert response.status_code == 200, response.text
    repeated = await client.post("/internal/worker-events", json=payload, headers=service_headers)
    assert repeated.json() == response.json()
    payload.update(
        event_type="utterance.final",
        idempotency_key="test:final:2",
        revision=2,
        text="Je tente de crocheter.",
    )
    assert (
        await client.post("/internal/worker-events", json=payload, headers=service_headers)
    ).status_code == 200
    rows = (await client.get(f"/api/v1/sessions/{session_id}/utterances")).json()
    assert len(rows) == 1 and rows[0]["revision"] == 2 and rows[0]["status"] == "FINAL_ASR"
    correction = {
        "expected_revision": 2,
        "text": "Je tente de crocheter la serrure.",
        "category": "IN_CHARACTER",
    }
    path = f"/api/v1/sessions/{session_id}/utterances/{utterance_id}"
    assert (await client.patch(path, json=correction)).status_code == 200
    assert (await client.patch(path, json=correction)).status_code == 409
    payload.update(
        event_type="utterance.classification",
        idempotency_key="test:classify:3",
        revision=3,
        interpretation={
            "clean_text": "J'attaque le dragon.",
            "category": "IN_CHARACTER",
            "category_confidence": 0.9,
        },
    )
    assert (
        await client.post("/internal/worker-events", json=payload, headers=service_headers)
    ).status_code == 200
    result = (await client.get(f"/api/v1/sessions/{session_id}/utterances")).json()[0]
    assert result["text"] == correction["text"]
    assert result["raw_text"] == "Je tente de crocheter."
    assert result["status"] == "HUMAN_CORRECTED"
    audit = (await client.get(path + "/revisions")).json()
    assert [r["source_type"] for r in audit] == [
        "utterance.partial",
        "utterance.final",
        "human",
        "utterance.classification",
    ]
    export = (await client.get(f"/api/v1/sessions/{session_id}/export")).json()
    assert len(export["revisions"]) == 4
    events = export["events"]
    assert [e["session_seq"] for e in events] == list(range(1, len(events) + 1))
    async with app.state.db.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(m.OutboxEvent)) == len(events)
    for extension in ["md", "txt"]:
        response = await client.get(f"/api/v1/sessions/{session_id}/export?format={extension}")
        assert correction["text"] in response.text
        assert "Inconnu" in response.text
    last_seq = events[-1]["session_seq"]
    assert (await client.get(f"/api/v1/sessions/{session_id}/events?after_seq={last_seq}")).json() == []


async def test_worker_auth_and_cross_session_sources(client, app):
    _, session_id = await lobby(client)
    await prepare(client, session_id)
    await client.post(f"/api/v1/sessions/{session_id}/start")
    data = {
        "session_id": session_id,
        "idempotency_key": "test:unknown:1",
        "event_type": "utterance.final",
        "utterance_id": str(uuid4()),
    }
    assert (await client.post("/internal/worker-events", json=data)).status_code == 401
    data["sources"] = [{"stream_id": str(uuid4()), "source_start_sample": 0, "source_end_sample": 100}]
    assert (
        await client.post(
            "/internal/worker-events",
            json=data,
            headers={"Authorization": "Bearer " + app.state.config.service_secret},
        )
    ).status_code == 422


async def test_enrollment_encryption_withdrawal_samples(client, app):
    await register(client)
    path = "/api/v1/voice-profiles"
    assert (await client.post(path + "/enroll/start", json={})).status_code == 409
    await client.post("/api/v1/consents", json={"scope": "voiceprint", "granted": True})
    assert (await client.post(path + "/enroll/start", json={"keep_reference_audio": True})).status_code == 409
    await client.post("/api/v1/consents", json={"scope": "reference_audio", "granted": True})
    attempt_id = (await client.post(path + "/enroll/start", json={"keep_reference_audio": True})).json()[
        "attempt_id"
    ]
    pcm = b"\x01\x01" * 16000 * 8
    for _ in range(3):
        assert (await client.post(path + f"/enroll/{attempt_id}/takes", content=pcm)).status_code == 200
    profile = await client.post(path + "/enroll/complete", json={"attempt_id": attempt_id})
    assert profile.status_code == 201, profile.text
    async with app.state.db.sessions() as db:
        row = await db.get(m.VoiceProfile, profile.json()["id"])
        assert b"0.99" not in row.embedding_ciphertext
        assert json.loads(
            Fernet(app.state.config.voice_encryption_key.encode()).decrypt(row.embedding_ciphertext)
        ) == [[1, 0], [0.99, 0.01]]
        sample = await db.scalar(select(m.VoiceSample))
        assert sample.audio_ciphertext != pcm
        sample_id = sample.id
    assert (await client.get(f"/api/v1/voice-samples/{sample_id}")).content == pcm
    profiles = (await client.get(path + "/me")).json()
    assert len(profiles[0]["samples"]) == 3
    await client.post("/api/v1/consents", json={"scope": "reference_audio", "granted": False})
    assert (await client.get(path + "/me")).json()[0]["samples"] == []
    await client.post("/api/v1/consents", json={"scope": "voiceprint", "granted": False})
    assert (await client.get(path + "/me")).json() == []
    assert (await client.get(f"/api/v1/voice-samples/{sample_id}")).status_code == 404


async def test_retention_and_profile_deletion(client, app):
    await register(client)
    async with app.state.db.sessions() as db:
        person = await db.scalar(select(m.Person))
        consent = m.Consent(person_id=person.id, scope="voiceprint", legal_text_hash="a" * 64)
        db.add(consent)
        await db.flush()
        profile = m.VoiceProfile(
            person_id=person.id,
            consent_id=consent.id,
            model_id="fixture",
            embedding_ciphertext=b"ciphertext",
            expires_at=now() - timedelta(seconds=1),
        )
        db.add(profile)
        await db.commit()
        await purge_expired(db)
        assert await db.get(m.VoiceProfile, profile.id) is None
    assert (await client.get("/api/v1/voice-profiles/me")).json() == []


async def test_ledger_concurrent_unique_sequence(client, app):
    import asyncio

    _, session_id = await lobby(client)

    async def emit(index):
        async with app.state.db.sessions() as db:
            event = await append_event(
                db, session_id, "device.quality", {"index": index}, f"concurrent:{index}"
            )
            await db.commit()
            return event.seq

    sequences = await asyncio.gather(*(emit(i) for i in range(10)))
    assert sorted(sequences) == list(range(2, 12))


async def test_restart_persistence(client, app):
    _, session_id = await lobby(client)
    new_app = create_app(app.state.config, app.state.gpu)
    if app.state.test_schema:
        new_app.state.db.engine = new_app.state.db.engine.execution_options(
            schema_translate_map={None: app.state.test_schema}
        )
        new_app.state.db.sessions.configure(bind=new_app.state.db.engine)
    async with Browser(
        transport=httpx.ASGITransport(app=new_app), base_url="http://test", cookies=client.cookies
    ) as fresh:
        assert (await fresh.get(f"/api/v1/sessions/{session_id}")).status_code == 200
        assert len((await fresh.get(f"/api/v1/sessions/{session_id}/events")).json()) == 1
    await new_app.state.db.engine.dispose()


def test_production_rejects_unsafe_configuration():
    with pytest.raises(ValueError, match="SERVICE_SECRET"):
        Settings(app_mode="production", service_secret="")
    with pytest.raises(ValueError, match="HTTPS"):
        Settings(
            app_mode="production",
            service_secret="s" * 40,
            voice_encryption_key=Fernet.generate_key().decode(),
            cookie_secure=False,
        )


async def test_wide_audio_sample_positions_and_ledger_counters(client, app):
    _, session_id = await lobby(client)
    device_id = await prepare(client, session_id)
    await client.post(f"/api/v1/sessions/{session_id}/start")
    payload = {
        "session_id": session_id,
        "event_type": "utterance.final",
        "idempotency_key": "test:wide:1",
        "utterance_id": str(uuid4()),
        "text": "Une longue aventure",
        "start_ms": 0,
        "end_ms": 2000,
        "sources": [
            {"stream_id": device_id, "source_start_sample": 2**40, "source_end_sample": 2**40 + 32000}
        ],
    }
    result = await client.post(
        "/internal/worker-events",
        json=payload,
        headers={"Authorization": "Bearer " + app.state.config.service_secret},
    )
    assert result.status_code == 200, result.text
    projection = (await client.get(f"/api/v1/sessions/{session_id}/utterances")).json()[0]
    assert projection["sources"][0]["source_start_sample"] == 2**40
    async with app.state.db.sessions() as db:
        session = await db.get(m.Session, session_id)
        session.event_seq = 2**32
        await db.flush()
        event = await append_event(db, session_id, "audio.gap", {}, "wide:ledger:1")
        await db.commit()
        assert event.seq == 2**32 + 1


async def test_device_reuse_and_quota_apply_to_active_microphones(client, app):
    _, session_id = await lobby(client)
    app.state.config.max_devices_per_session = 1
    first = await prepare(client, session_id)
    state = (await client.get(f"/api/v1/sessions/{session_id}")).json()
    body = {"name": "Téléphone retrouvé", "participant_ids": [state["own_participant_id"]]}
    second = (await client.post(f"/api/v1/sessions/{session_id}/devices", json=body)).json()["id"]
    assert (
        await client.patch(f"/api/v1/sessions/{session_id}/devices/{second}", json={"status": "READY"})
    ).status_code == 409
    await client.patch(f"/api/v1/sessions/{session_id}/devices/{first}", json={"status": "REGISTERED"})
    assert (
        await client.patch(f"/api/v1/sessions/{session_id}/devices/{second}", json={"status": "READY"})
    ).status_code == 200
    reused = await client.post(f"/api/v1/sessions/{session_id}/devices", json={**body, "device_id": second})
    assert reused.status_code == 201 and reused.json()["id"] == second
    assert len((await client.get(f"/api/v1/sessions/{session_id}")).json()["devices"]) == 2
    app.state.audio_devices.add(second)
    assert (
        await client.post(f"/api/v1/sessions/{session_id}/devices", json={**body, "device_id": second})
    ).status_code == 409
    app.state.audio_devices.clear()


async def test_device_reuse_cannot_take_over_another_participants_microphone(client, app):
    _, session_id = await lobby(client)
    device = await prepare(client, session_id)
    invitation = (await client.post(f"/api/v1/sessions/{session_id}/invite", json={})).json()
    async with Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") as guest:
        joined = (
            await guest.post(
                "/api/v1/invitations/redeem", json={"token": invitation["token"], "display_name": "Invité"}
            )
        ).json()
        result = await guest.post(
            f"/api/v1/sessions/{session_id}/devices",
            json={
                "device_id": device,
                "name": "Fausse reprise",
                "participant_ids": [joined["participant_id"]],
            },
        )
        assert result.status_code == 403


async def test_snapshot_keyset_paginates_long_history_and_has_atomic_replay_cursor(client, app):
    _, session_id = await lobby(client)
    async with app.state.db.sessions() as db:
        for index in range(1100):
            db.add(
                m.Utterance(
                    session_id=session_id,
                    start_ms=float(index // 2),
                    end_ms=float(index // 2) + 1,
                    text=f"Réplique {index}",
                    raw_text=f"Réplique {index}",
                    status="FINAL_ASR",
                )
            )
        await db.commit()
    page = (await client.get(f"/api/v1/sessions/{session_id}/snapshot")).json()
    assert len(page["utterances"]) == 500 and page["total_visible"] == 1100
    assert page["utterances"][0]["start_ms"] >= 300
    seen = {u["utterance_id"] for u in page["utterances"]}
    while page["older_cursor"]:
        cursor = page["older_cursor"]
        page = (
            await client.get(
                f"/api/v1/sessions/{session_id}/snapshot?before_ms={cursor['start_ms']}&before_id={cursor['utterance_id']}"
            )
        ).json()
        ids = {u["utterance_id"] for u in page["utterances"]}
        assert not seen.intersection(ids)
        seen.update(ids)
    assert len(seen) == 1100
    seq = page["session_seq"]
    async with app.state.db.sessions() as db:
        event = await append_event(
            db, session_id, "device.quality", {"status": "READY"}, "test:after:snapshot"
        )
        await db.commit()
    replay = (await client.get(f"/api/v1/sessions/{session_id}/events?after_seq={seq}")).json()
    assert [e["session_seq"] for e in replay] == [event.seq]
    assert (await client.get(f"/api/v1/sessions/{session_id}/snapshot?before_ms=10")).status_code == 422


async def test_identified_speaker_preserves_declared_character_and_human_clear(client, app):
    _, session_id = await lobby(client)
    device = await prepare(client, session_id)
    await client.post(f"/api/v1/sessions/{session_id}/start")
    state = (await client.get(f"/api/v1/sessions/{session_id}")).json()
    person_id = state["participants"][0]["person"]["id"]
    async with app.state.db.sessions() as db:
        character = m.Character(campaign_id=state["campaign_id"], name="Lyr", owner_person_id=person_id)
        db.add(character)
        consent = m.Consent(person_id=person_id, scope="voiceprint", legal_text_hash="a" * 64)
        db.add(consent)
        await db.flush()
        db.add(
            m.VoiceProfile(
                person_id=person_id,
                consent_id=consent.id,
                model_id="fixture",
                embedding_ciphertext=b"fixture-not-read",
            )
        )
        participant = await db.get(m.SessionParticipant, state["own_participant_id"])
        participant.character_id = character.id
        await db.commit()
        character_id = character.id
    payload = {
        "session_id": session_id,
        "utterance_id": str(uuid4()),
        "person_id": person_id,
        "text": "Je parle.",
        "start_ms": 0,
        "end_ms": 1000,
        "event_type": "utterance.final",
        "idempotency_key": "test:declared:1",
        "sources": [{"stream_id": device, "source_start_sample": 0, "source_end_sample": 16000}],
    }
    headers = {"Authorization": "Bearer " + app.state.config.service_secret}
    assert (await client.post("/internal/worker-events", json=payload, headers=headers)).status_code == 200
    row = (await client.get(f"/api/v1/sessions/{session_id}/snapshot")).json()["utterances"][0]
    assert row["person_id"] == person_id and row["character_id"] == character_id
    assert (
        await client.patch(
            f"/api/v1/sessions/{session_id}/utterances/{row['utterance_id']}",
            json={
                "expected_revision": row["revision"],
                "text": "Je parle comme PNJ.",
                "person_id": person_id,
                "character_id": None,
                "category": "GM_NARRATION",
            },
        )
    ).status_code == 200
    payload.update(revision=2, idempotency_key="test:declared:2")
    await client.post("/internal/worker-events", json=payload, headers=headers)
    final = (await client.get(f"/api/v1/sessions/{session_id}/snapshot")).json()["utterances"][0]
    assert final["character_id"] is None and final["text"] == "Je parle comme PNJ."
