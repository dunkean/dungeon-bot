"""Player side conversations remain durable without entering the shared journal."""
from uuid import uuid4

import httpx
from conftest import Browser, lobby, prepare, register
from dungeonbot.knowledge import claim_job, process_job


async def join(app, gm, session_id, email):
    browser = Browser(transport=httpx.ASGITransport(app=app), base_url="http://test")
    me = await register(browser, email, email.split("@")[0])
    token = (await gm.post(f"/api/v1/sessions/{session_id}/invite", json={})).json()["token"]
    response = await browser.post("/api/v1/invitations/redeem",
        json={"token": token, "display_name": email.split("@")[0]})
    assert response.status_code == 200, response.text
    return browser, me["person"]["id"], response.json()["participant_id"]


async def test_player_can_write_only_to_gm_with_private_persistence_and_reply(app, client):
    _, session_id = await lobby(client)
    gm_id = (await client.get("/api/v1/me")).json()["person"]["id"]
    alice, alice_id, _ = await join(app, client, session_id, "private-alice@example.org")
    bob, bob_id, bob_participant = await join(app, client, session_id, "private-bob@example.org")
    base = f"/api/v1/sessions/{session_id}"
    try:
        await client.patch(base + f"/participants/{bob_participant}", json={"is_compute_provider": True})
        data = {"recipient_person_id": gm_id, "body": "SECRET-PLAYER-TO-MD", "client_id": str(uuid4())}
        sent = await alice.post(base + "/private-messages", json=data)
        assert sent.status_code == 201, sent.text
        assert (await alice.post(base + "/private-messages", json=data)).json()["id"] == sent.json()["id"]
        assert (await client.get(base + "/private-messages")).json()["unread"] == 1
        assert "SECRET-PLAYER-TO-MD" in (await alice.get(base + "/private-messages")).text
        assert (await bob.get(base + "/private-messages")).json()["items"] == []
        assert (await alice.post(base + "/private-messages", json={**data,
            "client_id": str(uuid4()), "recipient_person_id": bob_id})).status_code == 403
        assert (await bob.post(base + f"/private-messages/{sent.json()['id']}/read")).status_code == 404
        assert (await client.post(base + f"/private-messages/{sent.json()['id']}/read")).status_code == 200
        assert (await client.post(base + "/private-messages", json={"recipient_person_id": alice_id,
            "body": "MD-PRIVATE-REPLY", "client_id": str(uuid4())})).status_code == 201
        for path in ("/events", "/snapshot", "/export?format=json"):
            result = await (client if path.startswith("/export") else bob).get(base + path)
            assert result.status_code == 200, result.text
            assert "SECRET-PLAYER-TO-MD" not in result.text
            assert "MD-PRIVATE-REPLY" not in result.text
        assert "SECRET-PLAYER-TO-MD" in (await alice.get("/api/v1/me/export")).text
        assert "SECRET-PLAYER-TO-MD" not in (await bob.get("/api/v1/me/export")).text
        assert (await alice.request("DELETE", "/api/v1/me", json={"confirmation": "SUPPRIMER",
            "password": "Secret-passphrase-123"})).status_code == 204
        assert (await client.get(base + "/private-messages")).json()["items"] == []
    finally:
        await alice.aclose()
        await bob.aclose()


async def test_private_rule_question_answer_is_author_and_gm_only_even_for_compute_provider(app, client):
    _, session_id = await lobby(client)
    await prepare(client, session_id)
    assert (await client.post(f"/api/v1/sessions/{session_id}/start")).status_code == 200
    alice, _, _ = await join(app, client, session_id, "agent-alice@example.org")
    bob, _, bob_participant = await join(app, client, session_id, "agent-bob@example.org")
    base = f"/api/v1/sessions/{session_id}"
    try:
        await client.patch(base + f"/participants/{bob_participant}", json={"is_compute_provider": True})
        question = "Comment fonctionne la concentration ?"
        queued = await alice.post(base + "/knowledge/private-questions", json={"question": question})
        assert queued.status_code == 202, queued.text
        assert queued.json()["items"]
        while identifier := await claim_job(app):
            await process_job(app, identifier)
        own = (await alice.get(base + "/knowledge/private-questions")).json()["items"]
        gm = (await client.get(base + "/knowledge/private-questions")).json()["items"]
        assert own == gm
        assert own[0]["status"] == "answered" and own[0]["result"]["citations"]
        assert own[0]["visibility"] == "private"
        assert (await bob.get(base + "/knowledge/private-questions")).json()["items"] == []
        for browser in (client, alice, bob):
            for path in ("/knowledge", "/events", "/snapshot", "/export?format=json"):
                result = await browser.get(base + path)
                assert result.status_code in ({200, 403} if path.startswith("/export") else {200}), result.text
                assert question not in result.text
        assert question in (await alice.get("/api/v1/me/export")).text
        assert question not in (await bob.get("/api/v1/me/export")).text
        # The durable question survives a reload; personal erasure removes it for the MD too.
        assert (await alice.get(base + "/knowledge/private-questions")).json()["items"] == own
        assert (await alice.request("DELETE", "/api/v1/me", json={"confirmation": "SUPPRIMER",
            "password": "Secret-passphrase-123"})).status_code == 204
        assert (await client.get(base + "/knowledge/private-questions")).json()["items"] == []
    finally:
        await alice.aclose()
        await bob.aclose()
