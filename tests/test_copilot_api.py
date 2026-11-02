"""ASGI integration coverage, run by the repository's normal pytest/CI environment."""
from datetime import timedelta
from uuid import uuid4

from conftest import lobby, prepare
from cryptography.fernet import Fernet
from dungeonbot import models as m
from sqlalchemy import select
from test_scenario_api import join


def note(**changes):
    return {"client_id": str(uuid4()), "title": "Une note", "body": "Un détail vérifié par le MD.",
            "status": "confirmed", "visibility": "gm", **changes}


async def test_copilot_role_guards_preview_and_targeted_sharing(app, client):
    _, session_id = await lobby(client)
    alice, alice_id, _ = await join(app, client, session_id, "alice-copilot@example.org")
    bob, bob_id, bob_participant = await join(app, client, session_id, "bob-copilot@example.org")
    base = f"/api/v1/sessions/{session_id}/copilot"
    try:
        payload = note(title="SECRET-KEY-701", visibility="selected", recipient_ids=[alice_id])
        content = {key:value for key,value in payload.items() if key != "client_id"}
        preview = await client.post(base + "/preview", json={"person_id": bob_id, "memory": content})
        assert preview.status_code == 200, preview.text
        assert not preview.json()["visible"] and preview.json()["item"] is None
        assert (await client.get(base + "/memories")).json()["items"] == []
        created = await client.post(base + "/memories", json=payload)
        assert created.status_code == 201, created.text
        identifier = created.json()["id"]
        assert (await client.post(base + "/memories", json=payload)).json()["id"] == identifier
        assert (await client.post(base + "/memories", json={**payload,"recipient_ids":[bob_id]})).status_code == 409
        assert len((await alice.get(base + "/memories")).json()["items"]) == 1
        assert (await alice.get(base + "/memories")).json()["items"][0]["sources"] == []
        assert (await bob.get(base + "/memories")).json()["items"] == []
        for path in (base,):
            assert (await alice.get(path)).status_code == 403
        assert (await alice.post(base + "/help", json={"intent":"retrieve","question":"Secret"})).status_code == 403
        assert (await alice.post(base + "/recap")).status_code == 403
        assert (await alice.post(base + "/memories", json=note())).status_code == 403
        assert "SECRET-KEY-701" not in (await bob.get(f"/api/v1/sessions/{session_id}/events")).text
        assert "SECRET-KEY-701" not in (await client.get(f"/api/v1/sessions/{session_id}/export?format=json")).text
        assert (await client.patch(f"/api/v1/sessions/{session_id}/participants/{bob_participant}", json={"is_player":False,"is_compute_provider":True})).status_code == 200
        assert (await bob.get(base + "/memories")).status_code == 403
        plugins = (await client.get(f"/api/v1/sessions/{session_id}/plugins")).json()
        assert (await client.patch(f"/api/v1/sessions/{session_id}/plugins", json={"expected_version":plugins["version"],"enabled":{"gm-assistant":False}})).status_code == 200
        assert (await client.get(base)).status_code == 409
    finally:
        await alice.aclose()
        await bob.aclose()


async def test_recap_requires_explicit_approval_and_rechecks_source_revisions(app, client):
    _, session_id = await lobby(client)
    base = f"/api/v1/sessions/{session_id}/copilot"
    async with app.state.db.sessions() as db:
        utterance = m.Utterance(session_id=session_id, start_ms=0, end_ms=1000, status="FINAL_ASR",
            text="Nous promettons de retrouver le frère de Néra.", revision=1, needs_review=False)
        db.add(utterance)
        await db.commit()
        utterance_id = utterance.id
    generated = await client.post(base + "/recap")
    assert generated.status_code == 200, generated.text
    draft = generated.json()
    assert draft["recap"]["status"] == "draft"
    assert (await client.get(base + "/memories")).json()["items"] == []
    proposal = draft["recap"]["proposals"][0]
    approval = {"expected_version":draft["recap_version"], "notes":[{
        "id":proposal["id"],"title":"Promesse à Néra","body":"Le groupe promet de retrouver son frère."}]}
    approved = await client.post(base + "/recap/approve", json=approval)
    assert approved.status_code == 200, approved.text
    assert len(approved.json()["memory_ids"]) == 1
    assert (await client.post(base + "/recap/approve", json=approval)).status_code == 409
    memory = (await client.get(base + "/memories")).json()["items"][0]
    assert memory["status"] == "confirmed" and memory["visibility"] == "gm"
    async with app.state.db.sessions() as db:
        row = await db.get(m.Utterance, utterance_id)
        row.revision, row.text = 2, "Nous n’avons fait aucune promesse."
        await db.commit()
    assert (await client.get(base)).json()["recap"]["stale"]
    assert (await client.get(base + "/memories")).json()["items"][0]["stale"]


async def test_lexicon_corrects_future_automatic_text_without_overwriting_raw_or_human(app, client):
    _, session_id = await lobby(client)
    device_id = await prepare(client, session_id)
    assert (await client.post(f"/api/v1/sessions/{session_id}/start")).status_code == 200
    created = await client.post(f"/api/v1/sessions/{session_id}/copilot/memories", json=note(
        title="Néra", kind="lexicon", aliases=["Neira"], visibility="table"))
    assert created.status_code == 201, created.text
    identifier = str(uuid4())
    payload = {"session_id":session_id,"event_type":"utterance.final","utterance_id":identifier,
        "revision":1,"idempotency_key":"lexicon:event:1","text":"Neira attend au port.",
        "sources":[{"stream_id":device_id,"source_start_sample":0,"source_end_sample":16000}]}
    headers = {"Authorization":"Bearer " + app.state.config.service_secret}
    response = await client.post("/internal/worker-events", json=payload, headers=headers)
    assert response.status_code == 200, response.text
    async with app.state.db.sessions() as db:
        row = await db.get(m.Utterance, identifier)
        assert row.text == "Néra attend au port." and row.raw_text == "Neira attend au port."
        row.text, row.human_locked_at, row.status = "Nom choisi par le MD.", m.now(), "HUMAN_CORRECTED"
        await db.commit()
    assert (await client.post("/internal/worker-events", json={**payload,"revision":2,"idempotency_key":"lexicon:event:2"}, headers=headers)).status_code == 200
    async with app.state.db.sessions() as db:
        assert (await db.get(m.Utterance, identifier)).text == "Nom choisi par le MD."


async def test_replay_is_sample_bounded_and_respects_current_audio_consent(app, client):
    _, session_id = await lobby(client)
    device_id = await prepare(client, session_id)
    pcm = bytes(range(200)) * 4
    async with app.state.db.sessions() as db:
        session = await db.get(m.Session, session_id)
        session.settings_json = {**session.settings_json,"retain_audio":True}
        participant = await db.scalar(select(m.SessionParticipant).where(m.SessionParticipant.session_id == session_id))
        db.add(m.Consent(person_id=participant.person_id,scope="session_audio",legal_text_hash="fixture"))
        utterance = m.Utterance(session_id=session_id,start_ms=0,end_ms=1000,status="FINAL_ASR",text="Extrait",revision=1)
        db.add(utterance)
        await db.flush()
        db.add(m.UtteranceSource(utterance_id=utterance.id,stream_id=device_id,source_start_sample=100,source_end_sample=300))
        db.add(m.RetainedAudio(session_id=session_id,device_id=device_id,start_sample=0,end_sample=400,start_ms=0,end_ms=25,
            audio_ciphertext=Fernet(app.state.config.voice_encryption_key.encode()).encrypt(pcm),retention_until=m.now()+timedelta(hours=1)))
        await db.commit()
        identifier = utterance.id
    path = f"/api/v1/sessions/{session_id}/copilot/utterances/{identifier}/audio"
    response = await client.get(path)
    assert response.status_code == 200, response.text
    assert response.content == pcm[200:600]
    assert response.headers["x-audio-format"] == "pcm16le;rate=16000;channels=1"
    async with app.state.db.sessions() as db:
        consent = await db.scalar(select(m.Consent).where(m.Consent.scope == "session_audio"))
        consent.withdrawn_at = m.now()
        await db.commit()
    assert (await client.get(path)).status_code == 404
