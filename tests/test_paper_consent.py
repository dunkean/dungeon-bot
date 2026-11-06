"""Table-link lobbies: consent is signed on paper, recorded by the app, and still works like any other."""
from conftest import lobby, prepare
from dungeonbot import models as m
from dungeonbot.consent_checks import PAPER_SCOPES, adopt_paper_lobbies, record_paper_consent
from sqlalchemy import delete, select
from test_lobby_chat import Table, phone


async def rows_of(app, person_id):
    async with app.state.db.sessions() as db:
        return list((await db.scalars(select(m.Consent).where(m.Consent.person_id == person_id))).all())


async def test_joining_records_every_scope_on_paper_without_asking(app, client):
    _, session = await lobby(client)
    base = f"/api/v1/sessions/{session}"
    token = (await client.post(base + "/seat-link")).json()["url"].split("#", 1)[1]
    async with phone(app) as browser:
        peek = await browser.post("/api/v1/seat-invite/peek", json={"token": token})
        assert peek.json()["consents"] == {}
        claimed = await browser.post("/api/v1/seat-invite/claim", json={"token": token, "player": "Alice"})
        assert claimed.status_code == 200, claimed.text
        rows = await rows_of(app, claimed.json()["person"]["id"])
        assert {row.scope for row in rows} == set(PAPER_SCOPES)
        assert {row.method for row in rows} == {"paper"} and all(row.legal_text_hash for row in rows)
        exported = (await browser.get("/api/v1/me/export")).json()
        assert {row["scope"] for row in exported["consents"]} == set(PAPER_SCOPES)


async def test_a_table_link_lobby_opens_to_the_remote_agent_by_default(app, client):
    _, session = await lobby(client)
    base = f"/api/v1/sessions/{session}"
    assert not (await client.get(base)).json()["settings"].get("remote_llm_opt_in")
    await client.post(base + "/seat-link")
    assert (await client.get(base)).json()["settings"]["remote_llm_opt_in"] is True


async def test_the_owner_opening_a_microphone_is_covered(app, client):
    _, session = await lobby(client)
    base = f"/api/v1/sessions/{session}"
    await client.post(base + "/seat-link")
    state = (await client.get(base)).json()
    device = await client.post(base + "/devices", json={"name": "Micro", "participant_ids": [state["own_participant_id"]]})
    assert device.status_code == 201, device.text
    ready = await client.patch(base + f"/devices/{device.json()['id']}", json={"status": "READY"})
    assert ready.status_code == 200, ready.text
    me = (await client.get("/api/v1/me")).json()["person"]["id"]
    assert {row.scope for row in await rows_of(app, me)} == set(PAPER_SCOPES)


async def test_a_lobby_outside_the_table_link_still_asks(app, client):
    _, session = await lobby(client)
    base = f"/api/v1/sessions/{session}"
    state = (await client.get(base)).json()
    device = await client.post(base + "/devices", json={"name": "Micro", "participant_ids": [state["own_participant_id"]]})
    assert device.status_code == 201, device.text
    assert (await client.patch(base + f"/devices/{device.json()['id']}", json={"status": "READY"})).status_code == 409


async def test_a_live_lobby_needs_nothing_but_the_restart(app, client):
    async with Table(app, client) as table:
        alice = table.ids["Alice"]
        async with app.state.db.sessions() as db:
            await db.execute(delete(m.Consent).where(m.Consent.person_id == alice, m.Consent.method == "paper"))
            await db.execute(delete(m.Consent).where(m.Consent.scope == "remote_llm"))
            session = await db.get(m.Session, table.session)
            session.settings_json = {key: value for key, value in session.settings_json.items() if key != "paper_consent"}
            session.settings_json = {**session.settings_json, "remote_llm_opt_in": False}
            await db.commit()
        async with app.state.db.sessions() as db:
            await adopt_paper_lobbies(db)
            await db.commit()
        assert {row.scope for row in await rows_of(app, alice)} == set(PAPER_SCOPES)
        assert (await client.get(table.base)).json()["settings"]["remote_llm_opt_in"] is True


async def test_the_admin_can_turn_the_remote_agent_off_and_a_restart_keeps_it_off(app, client):
    async with Table(app, client) as table:
        async with app.state.db.sessions() as db:
            session = await db.get(m.Session, table.session)
            session.settings_json = {**session.settings_json, "remote_llm_opt_in": False}
            await db.commit()
        async with app.state.db.sessions() as db:
            await adopt_paper_lobbies(db)
            await db.commit()
        assert (await client.get(table.base)).json()["settings"]["remote_llm_opt_in"] is False


async def test_a_withdrawal_is_not_undone_while_seated(app, client):
    async with Table(app, client) as table:
        alice = table.ids["Alice"]
        withdrawn = await table.phones["Alice"].post("/api/v1/consents", json={"scope": "remote_llm", "granted": False})
        assert withdrawn.status_code == 200, withdrawn.text

        async def active():
            return {row.scope for row in await rows_of(app, alice) if row.withdrawn_at is None}

        assert "remote_llm" not in await active()
        async with app.state.db.sessions() as db:  # an API restart
            await adopt_paper_lobbies(db)
            await db.commit()
        assert "remote_llm" not in await active()
        seats = (await client.get(table.base + "/seats")).json()["seats"]
        seat = next(row for row in seats if row["player"] == "Alice")
        async with phone(app) as other:  # the silent reconnection of a phone
            taken = await other.post("/api/v1/seat-invite/claim", json={"token": table.token, "seat_id": seat["id"]})
            assert taken.status_code == 200, taken.text
        assert "remote_llm" not in await active()
        async with app.state.db.sessions() as db:  # joining by hand renews it
            await record_paper_consent(db, alice, rejoining=True)
            await db.commit()
        assert "remote_llm" in await active()


async def test_withdrawing_capture_still_stops_the_person_s_microphone(app, client):
    async with Table(app, client) as table:
        device = await prepare(client, table.session)
        await client.post("/api/v1/consents", json={"scope": "capture", "granted": False})
        async with app.state.db.sessions() as db:
            assert (await db.get(m.CaptureDevice, device)).status == "SUSPENDED"
            await adopt_paper_lobbies(db)
            await db.commit()
        me = (await client.get("/api/v1/me")).json()["person"]["id"]
        assert "capture" not in {row.scope for row in await rows_of(app, me) if row.withdrawn_at is None}


async def test_an_erased_person_is_not_recreated(app, client):
    async with Table(app, client) as table:
        alice = table.ids["Alice"]
        erased = await table.phones["Alice"].request("DELETE", "/api/v1/me", json={"confirmation": "SUPPRIMER"})
        assert erased.status_code == 204, erased.text
        async with app.state.db.sessions() as db:
            await adopt_paper_lobbies(db)
            await db.commit()
        assert await rows_of(app, alice) == []


async def test_a_paper_row_is_only_written_once(app, client):
    async with Table(app, client) as table:
        before = len(await rows_of(app, table.ids["Alice"]))
        async with app.state.db.sessions() as db:
            await adopt_paper_lobbies(db)
            await record_paper_consent(db, table.ids["Alice"], rejoining=True)
            await db.commit()
        assert len(await rows_of(app, table.ids["Alice"])) == before
