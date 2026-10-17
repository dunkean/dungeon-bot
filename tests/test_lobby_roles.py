import httpx
import pytest
from conftest import Browser, lobby, register
from dungeonbot import models as m
from dungeonbot.local_hosts import lease_access
from fastapi import HTTPException
from sqlalchemy import select


async def invited_account(app, gm, session_id):
    client = Browser(transport=httpx.ASGITransport(app=app), base_url="http://test")
    await register(client, "gpu@example.org", "Fournisseur")
    invitation = (await gm.post(f"/api/v1/sessions/{session_id}/invite", json={})).json()
    response = await client.post("/api/v1/invitations/redeem", json={"token": invitation["token"], "display_name": "Fournisseur"})
    assert response.status_code == 200, response.text
    return client, response.json()["participant_id"]


async def test_tablet_gm_and_player_provider_have_independent_permissions(app, client):
    campaign_id, session_id = await lobby(client)
    base = f"/api/v1/sessions/{session_id}"
    provider, participant_id = await invited_account(app, client, session_id)
    try:
        path = base + f"/participants/{participant_id}"
        assert (await provider.post(base + "/local-host")).status_code == 403
        assert (await provider.patch(path, json={"is_compute_provider": True})).status_code == 403
        assert (await client.patch(path, json={"is_compute_provider": True})).status_code == 200
        state = (await provider.get(base)).json()
        assert state["can_supply_compute"] and not state["can_manage"]
        assert next(p for p in state["participants"] if p["participant_id"] == participant_id)["roles"] == ["compute_provider", "player"]
        assert next(p for p in state["participants"] if p["roles"] == ["gm"])
        # Compute permission does not expose campaign administration or the private GM assistant.
        assert (await provider.post(base + "/ready")).status_code == 403
        assert (await provider.post(base + "/assistant", json={"question": "Résume"})).status_code == 403
        assert (await provider.patch(path, json={"role": "co_gm"})).status_code == 403
        assert (await provider.patch(base, json={"title": "Hacked"})).status_code == 403
        assert (await provider.delete(base)).status_code == 403
        assert (await provider.post(base + "/invite", json={})).status_code == 403
        pair = await provider.post(base + "/local-host")
        assert pair.status_code == 201, pair.text
        token = pair.json()["pairing_url"].split("#")[1]
        assert (await provider.post("/api/v1/local-host/claim", json={"pairing_token": token})).status_code == 200
        class Peer:
            closed = False
            last_seen = float("inf")
            health = {"ready": True, "mode": "demo"}
            async def close(self):
                self.closed = True
        peer = Peer()
        app.state.hosts.peers[session_id] = peer
        # Only the player's microphone is prepared. The GM's tablet needs no audio permission.
        await provider.post("/api/v1/consents", json={"scope": "capture", "granted": True})
        device = await provider.post(base + "/devices", json={"name": "Micro du joueur", "participant_ids": [participant_id]})
        assert device.status_code == 201, device.text
        await provider.patch(base + "/devices/" + device.json()["id"], json={"status": "READY"})
        assert (await client.post(base + "/ready")).status_code == 200
        assert (await client.post(base + "/start")).status_code == 200
        assert (await provider.post(base + "/pause")).status_code == 403
        assert (await client.post(base + "/pause")).status_code == 200
        # All three roles can be combined, while character ownership survives role-only edits.
        person_id = (await provider.get("/api/v1/me")).json()["person"]["id"]
        character = await client.post(f"/api/v1/campaigns/{campaign_id}/characters",
            json={"name": "Arin", "owner_person_id": person_id})
        assert character.status_code == 201, character.text
        await provider.patch(path, json={"character_id": character.json()["id"]})
        assert (await client.patch(path, json={"role": "co_gm"})).status_code == 200
        state = (await provider.get(base)).json()
        person = next(p for p in state["participants"] if p["participant_id"] == participant_id)
        assert set(person["roles"]) == {"gm", "player", "compute_provider"}
        assert person["character_id"] == character.json()["id"]
        assert (await client.patch(path, json={"role": "player", "is_compute_provider": False})).status_code == 200
        assert peer.closed and session_id not in app.state.hosts.peers
        async with app.state.db.sessions() as db:
            lease = await db.scalar(select(m.LocalHost).where(m.LocalHost.session_id == session_id))
            assert lease.revoked_at and lease.credential_hash is None
            with pytest.raises(HTTPException):
                await lease_access(db, lease)
            campaign = await db.get(m.Campaign, campaign_id)
            gm_person = (await client.get("/api/v1/me")).json()["user_id"]
            assert campaign.owner_user_id == gm_person
    finally:
        app.state.hosts.peers.clear()
        await provider.aclose()


async def test_external_provider_link_is_compute_only_and_cannot_access_gm_data(app, client):
    _, session_id = await lobby(client)
    base = f"/api/v1/sessions/{session_id}"
    pair = (await client.post(base + "/local-host")).json()
    token = pair["pairing_url"].split("#")[1]
    async with Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") as external:
        claimed = await external.post("/api/v1/local-host/claim", json={"pairing_token": token})
        assert claimed.status_code == 200, claimed.text
        headers = {"Authorization": "Bearer " + claimed.json()["credential"]}
        for route in (base, base + "/knowledge", base + "/snapshot"):
            assert (await external.get(route, headers=headers)).status_code == 401
        assert (await external.post(base + "/start", headers=headers)).status_code == 401
        assert (await external.post(base + "/assistant", json={"question": "Secrets du MJ"}, headers=headers)).status_code == 401
        assert (await external.post("/api/v1/local-host/claim", json={"pairing_token": token})).status_code == 401
    assert (await client.delete(base + "/local-host")).status_code == 204
    async with app.state.db.sessions() as db:
        lease = await db.scalar(select(m.LocalHost).where(m.LocalHost.session_id == session_id))
        with pytest.raises(HTTPException):
            await lease_access(db, lease)


async def test_player_role_can_be_combined_with_gm_without_compute(app, client):
    _, session_id = await lobby(client)
    base = f"/api/v1/sessions/{session_id}"
    state = (await client.get(base)).json()
    path = base + "/participants/" + state["own_participant_id"]
    assert (await client.patch(path, json={"is_player": True})).status_code == 200
    state = (await client.get(base)).json()
    own = next(p for p in state["participants"] if p["participant_id"] == state["own_participant_id"])
    assert set(own["roles"]) == {"gm", "player"}
    assert not own["is_compute_provider"]
