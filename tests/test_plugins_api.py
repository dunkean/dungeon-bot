from uuid import uuid4

from conftest import lobby
from dungeonbot import models as m
from test_scenario_api import join


async def test_plugin_activation_has_api_guard_and_core_transcript_survives(app, client):
    _, session_id = await lobby(client)
    base = f"/api/v1/sessions/{session_id}"
    state = (await client.get(base + "/plugins")).json()
    disabled = await client.patch(base + "/plugins", json={"expected_version": state["version"], "enabled": {"private-messages": False, "knowledge": False}})
    assert disabled.status_code == 200, disabled.text
    assert (await client.get(base + "/private-messages")).status_code == 409
    assert (await client.get(base + "/knowledge")).status_code == 409
    assert (await client.get(base + "/snapshot")).status_code == 200
    assert (await client.patch(base + "/plugins", json={"expected_version": state["version"], "enabled": {"scenario": False}})).status_code == 409


async def test_initiative_gm_only_mutations_and_hidden_data(app, client):
    _, session_id = await lobby(client)
    player, _, _ = await join(app, client, session_id, "init-player@example.org")
    base = f"/api/v1/sessions/{session_id}/initiative"
    try:
        added = await client.post(base + "/entries", json={"expected_version": 0, "name": "SECRET-NPC", "initiative": 20, "hidden": True})
        assert added.status_code == 201, added.text
        assert (await player.post(base + "/entries", json={"expected_version": 1, "name": "Cheat", "initiative": 100})).status_code == 403
        assert (await client.post(base + "/commands", json={"expected_version": 1, "action": "start"})).status_code == 200
        state = (await player.get(base)).json()
        assert state["entries"] == [] and state["active_entry_id"] is None
        assert "SECRET-NPC" not in str(state)
        assert (await client.post(base + "/commands", json={"expected_version": 1, "action": "next"})).status_code == 409
    finally:
        await player.aclose()


async def test_fightclub_import_owner_privacy_and_disabled_dependency(app, client):
    from test_fightclub_initiative import SAMPLE
    _, session_id = await lobby(client)
    alice, _, _ = await join(app, client, session_id, "sheets-alice@example.org")
    bob, _, _ = await join(app, client, session_id, "sheets-bob@example.org")
    base = f"/api/v1/sessions/{session_id}"
    try:
        imported = await alice.post(base + "/imports/fightclub", content=SAMPLE)
        assert imported.status_code == 201, imported.text
        assert len((await alice.get(base + "/sheets")).json()["items"]) == 1
        assert (await bob.get(base + "/sheets")).json()["items"] == []
        assert (await bob.delete(base + "/sheets/" + imported.json()["id"])).status_code == 403
        state = (await client.get(base + "/plugins")).json()
        blocked = await client.patch(base + "/plugins", json={"expected_version": state["version"], "enabled": {"character-sheets": False}})
        assert blocked.status_code == 422
        disabled = await client.patch(base + "/plugins", json={"expected_version": state["version"], "enabled": {"character-sheets": False, "import.fightclub": False}})
        assert disabled.status_code == 200
        assert (await alice.post(base + "/imports/fightclub", content=SAMPLE)).status_code == 409
        async with app.state.db.sessions() as db:
            assert await db.get(m.Character, imported.json()["id"])
        assert (await bob.get(base + "/private-messages?before=" + str(uuid4()))).status_code == 404
    finally:
        await alice.aclose()
        await bob.aclose()
