"""Full ASGI permission, transcript privacy and private-message regression tests."""
from pathlib import Path
from uuid import uuid4

import httpx
from conftest import Browser, lobby, prepare, register
from dungeonbot import models as m
from sqlalchemy import delete

SAMPLE = (Path(__file__).resolve().parents[1] / "examples/scenarios/le-phare-des-brumes.md").read_text(encoding="utf-8")


async def scenario(client, campaign_id, session_id, title="Le phare"):
    created = await client.post(f"/api/v1/campaigns/{campaign_id}/scenarios", json={"title": title})
    assert created.status_code == 201, created.text
    identifier = created.json()["id"]
    added = await client.post(f"/api/v1/scenarios/{identifier}/documents",
                              json={"filename": "phare.md", "text": SAMPLE})
    assert added.status_code == 201, added.text
    assert (await client.put(f"/api/v1/sessions/{session_id}/scenario", json={"scenario_id": identifier})).status_code == 200
    return identifier, added.json()["id"]


async def join(app, gm, session_id, email):
    browser = Browser(transport=httpx.ASGITransport(app=app), base_url="http://test")
    me = await register(browser, email, email.split("@")[0])
    token = (await gm.post(f"/api/v1/sessions/{session_id}/invite", json={})).json()["token"]
    joined = await browser.post("/api/v1/invitations/redeem", json={"token": token, "display_name": email.split("@")[0]})
    assert joined.status_code == 200, joined.text
    return browser, me["person"]["id"], joined.json()["participant_id"]


async def test_scenario_import_live_context_corrections_and_erasure(app, client):
    campaign_id, session_id = await lobby(client)
    scenario_id, document_id = await scenario(client, campaign_id, session_id)
    base = f"/api/v1/sessions/{session_id}/scenario"
    assert (await client.get(base)).json()["current_scene"] is None
    async with app.state.db.sessions() as db:
        final = m.Utterance(session_id=session_id, start_ms=1, end_ms=100, status="FINAL_ASR", text="Nous arrivons au port de Valombre.")
        partial = m.Utterance(session_id=session_id, start_ms=101, end_ms=200, status="PARTIAL", text="La crypte des marées")
        db.add_all([final, partial])
        await db.commit()
        final_id = final.id
    result = (await client.get(base)).json()
    assert "Valombre" in result["current_scene"]["title"]
    assert len(result["transcript_sources"]) == 1
    assert "Difficulté prévue par le MD : 12" in result["upcoming"][0]["details"]
    version = result["version"]
    selection = {"expected_version": version, "current_scene_id": result["scenes"][1]["id"], "completed": []}
    assert (await client.patch(base + "/progress", json=selection)).status_code == 200
    assert (await client.patch(base + "/progress", json=selection)).status_code == 409
    async with app.state.db.sessions() as db:
        row = await db.get(m.Utterance, final_id)
        row.text, row.revision = "Un échange sans lieu identifiable.", 2
        await db.commit()
    assert (await client.get(base)).json()["suggested_scene"] is None
    async with app.state.db.sessions() as db:
        await db.execute(delete(m.Utterance).where(m.Utterance.id == final_id))
        await db.commit()
    assert (await client.get(base)).json()["transcript_sources"] == []
    assert (await client.delete(f"/api/v1/scenarios/{scenario_id}/documents/{document_id}")).status_code == 204
    result = (await client.get(base)).json()
    assert result["current_scene"] is None and not result["passages"]


async def test_player_and_compute_provider_cannot_read_documents_context_or_ask(app, client):
    campaign_id, session_id = await lobby(client)
    scenario_id, document_id = await scenario(client, campaign_id, session_id)
    player, _, participant_id = await join(app, client, session_id, "provider@example.org")
    try:
        assert (await client.patch(f"/api/v1/sessions/{session_id}/participants/{participant_id}", json={"is_compute_provider": True})).status_code == 200
        for path in [f"/campaigns/{campaign_id}/scenarios", f"/scenarios/{scenario_id}/documents",
                     f"/scenarios/{scenario_id}/documents/{document_id}", f"/sessions/{session_id}/scenario"]:
            assert (await player.get("/api/v1" + path)).status_code in {403, 404}
        assert (await player.post(f"/api/v1/sessions/{session_id}/scenario/questions", json={"question": "Les secrets"})).status_code == 403
        other = await client.post("/api/v1/campaigns", json={"name": "Autre campagne"})
        other_session = (await client.post(f"/api/v1/campaigns/{other.json()['id']}/sessions", json={"title": "Autre partie"})).json()["id"]
        assert (await client.put(f"/api/v1/sessions/{other_session}/scenario", json={"scenario_id": scenario_id})).status_code == 404
    finally:
        await player.aclose()


async def test_private_delivery_idempotency_receipts_and_no_shared_export_leak(app, client):
    _, session_id = await lobby(client)
    alice, alice_id, _ = await join(app, client, session_id, "alice@example.org")
    bob, _, _ = await join(app, client, session_id, "bob@example.org")
    base = f"/api/v1/sessions/{session_id}/private-messages"
    try:
        data = {"recipient_person_id": alice_id, "body": "SECRET-CONQUE-918", "client_id": str(uuid4())}
        response = await client.post(base, json=data)
        assert response.status_code == 201, response.text
        message = response.json()
        assert (await client.post(base, json=data)).json()["id"] == message["id"]
        assert (await alice.get(base)).json()["unread"] == 1
        assert (await bob.get(base)).json()["items"] == []
        assert (await bob.post(base + f"/{message['id']}/read")).status_code == 404
        assert (await alice.post(base + f"/{message['id']}/read")).status_code == 200
        assert (await alice.get(base)).json()["unread"] == 0
        assert (await bob.post(base, json=data)).status_code == 403
        assert (await client.post(base, json={**data, "body": "Different"})).status_code == 409
        export = await client.get(f"/api/v1/sessions/{session_id}/export?format=json")
        assert "SECRET-CONQUE-918" not in export.text
        history = await alice.get(f"/api/v1/sessions/{session_id}/events")
        assert "SECRET-CONQUE-918" not in history.text
        assert "SECRET-CONQUE-918" in (await alice.get("/api/v1/me/export")).text
        assert "SECRET-CONQUE-918" not in (await bob.get("/api/v1/me/export")).text
    finally:
        await alice.aclose()
        await bob.aclose()


async def test_scenario_scope_versions_and_withdrawn_capture(app, client):
    campaign_id, session_id = await lobby(client)
    first, _ = await scenario(client, campaign_id, session_id)
    base = f"/api/v1/sessions/{session_id}/scenario"
    old_version = (await client.get(base)).json()["version"]
    await client.put(base, json={"scenario_id": None})
    await client.put(base, json={"scenario_id": first})
    assert (await client.patch(base + "/progress", json={"expected_version": old_version})).status_code == 409
    device_id = await prepare(client, session_id)
    async with app.state.db.sessions() as db:
        utterance = m.Utterance(session_id=session_id, start_ms=0, end_ms=100, status="FINAL_ASR", text="Le port de Valombre")
        db.add(utterance)
        await db.flush()
        db.add(m.UtteranceSource(utterance_id=utterance.id, stream_id=device_id, source_start_sample=0, source_end_sample=1600))
        await db.commit()
    assert (await client.get(base)).json()["current_scene"]
    assert (await client.post("/api/v1/consents", json={"scope": "capture", "granted": False})).status_code == 200
    assert (await client.get(base)).json()["current_scene"] is None


async def test_private_message_pagination_and_foreign_cursor_are_scoped(app, client):
    _, session_id = await lobby(client)
    alice, alice_id, _ = await join(app, client, session_id, "alice-pages@example.org")
    bob, _, _ = await join(app, client, session_id, "bob-pages@example.org")
    gm_id = (await client.get("/api/v1/me")).json()["person"]["id"]
    base = f"/api/v1/sessions/{session_id}/private-messages"
    try:
        async with app.state.db.sessions() as db:
            for index in range(105):
                db.add(m.PrivateMessage(session_id=session_id, sender_person_id=gm_id,
                    recipient_person_id=alice_id, body=f"Private {index}", client_id=str(uuid4())))
            await db.commit()
        first = (await alice.get(base)).json()
        assert len(first["items"]) == 100 and first["unread"] == 105
        second = (await alice.get(base + "?before=" + first["next_before"])).json()
        assert len(second["items"]) == 5 and second["next_before"] is None
        assert {m["id"] for m in first["items"]}.isdisjoint(m["id"] for m in second["items"])
        assert (await bob.get(base + "?before=" + first["next_before"])).status_code == 404
    finally:
        await alice.aclose()
        await bob.aclose()


async def test_delegated_gm_can_import_without_being_lobby_owner_and_loses_access_on_revoke(app, client):
    campaign_id, session_id = await lobby(client)
    gm, _, participant_id = await join(app, client, session_id, "delegated-md@example.org")
    role_path = f"/api/v1/sessions/{session_id}/participants/{participant_id}"
    try:
        assert (await client.patch(role_path, json={"role": "co_gm"})).status_code == 200
        scenario_id, document_id = await scenario(gm, campaign_id, session_id)
        assert (await gm.get(f"/api/v1/scenarios/{scenario_id}/documents/{document_id}")).status_code == 200
        assert (await client.patch(role_path, json={"role": "player"})).status_code == 200
        assert (await gm.get(f"/api/v1/scenarios/{scenario_id}/documents/{document_id}")).status_code == 403
    finally:
        await gm.aclose()
