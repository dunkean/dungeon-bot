"""Roster, taking a persona back, companions, retention of seated guests and several connections."""
import asyncio
import json
import os
import socket
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from time import time
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
import websockets
from conftest import Browser, lobby, prepare
from dungeonbot import models as m
from dungeonbot.realtime import session_roster, worker_hello
from dungeonbot.retention import purge_expired
from dungeonbot.security import now
from sqlalchemy import select, text

CONSENTS = ["capture", "voiceprint"]
PCM = b"\1\0" * 160000
ROOT = Path(__file__).resolve().parents[1]


def phone(app):
    return Browser(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def open_table(client):
    _, session_id = await lobby(client)
    base = f"/api/v1/sessions/{session_id}"
    token = (await client.post(base + "/seat-link")).json()["url"].split("#", 1)[1]
    return session_id, base, token


async def claim(browser, token, status=200, **body):
    reply = await browser.post("/api/v1/seat-invite/claim", json={"token": token, "consents": CONSENTS, **body})
    assert reply.status_code == status, reply.text
    return reply.json()


async def enroll(browser, session_id, as_person=None):
    query = f"?session_id={session_id}" + (f"&as_person={as_person}" if as_person else "")
    attempt = (await browser.post(f"/api/v1/voice-profiles/enroll/start{query}", json={})).json()["attempt_id"]
    for _ in range(3):
        assert (await browser.post(f"/api/v1/voice-profiles/enroll/{attempt}/takes{query}", content=PCM)).status_code == 200
    done = await browser.post(f"/api/v1/voice-profiles/enroll/complete{query}", json={"attempt_id": attempt})
    assert done.status_code == 201, done.text


async def member(browser, base, player):
    rows = (await browser.get(base + "/roster")).json()["members"]
    return next((row for row in rows if row["player"] == player), None)


async def test_roster_shape_is_per_person_and_free_of_secrets(app, client):
    _, session_id = await lobby(client)
    base = f"/api/v1/sessions/{session_id}"
    await client.put(base + "/seats", json={"seats": [{"player": "Alice", "character": "Arin"}, {"player": "Carole", "role": "gm"}]})
    token = (await client.post(base + "/seat-link")).json()["url"].split("#", 1)[1]
    await client.post(base + "/admin-link")
    seats = (await client.get(base + "/seats")).json()["seats"]
    alice = phone(app)
    try:
        person = (await claim(alice, token, seat_id=seats[0]["id"]))["person"]["id"]
        peek = await alice.post("/api/v1/seat-invite/peek", json={"token": token})
        roster = await alice.get(base + "/roster")
        data = roster.json()
        assert data["me"] == person and data["manager"] is False
        assert set(data["members"][0]) == {"seat_id", "person_id", "player", "character", "role", "is_manager", "online",
                                           "clients", "added", "host", "mic", "streams", "initiative_bonus", "npcs",
                                           "saves", "voice_ready"}
        free = next(row for row in data["members"] if row["player"] == "Carole")
        assert (free["person_id"], free["role"], free["voice_ready"]) == (None, "gm", False)
        # The owner has no seat: one chat row, nothing that makes them a speaker.
        owner = next(row for row in data["members"] if row["player"] == "MJ")
        assert owner["is_manager"] is True and owner["seat_id"].startswith("p-")
        chat = await alice.post(base + "/chat", json={"client_id": str(__import__("uuid").uuid4()), "body": "/qui"})
        session = await client.get(base)
        for payload in (peek.text, roster.text, chat.text, (await alice.get(base + "/chat")).text, session.text):
            for secret in ("resume_hash", "invitation_id", '"ct"', "admin_links", "person_sheets"):
                assert secret not in payload
    finally:
        await alice.aclose()


async def test_patch_rights_and_validation(app, client):
    session_id, base, token = await open_table(client)
    alice, bob = phone(app), phone(app)
    try:
        seat = (await claim(alice, token, player="Alice", character="Arin", initiative_bonus=2))["seat"]
        assert seat["initiative_bonus"] == 2
        await claim(bob, token, player="Bob")
        url = base + f"/roster/{seat['id']}"
        changed = await alice.patch(url, json={"initiative_bonus": 4, "character": "Arin le Brave", "player": "Alice B"})
        assert changed.status_code == 200, changed.text
        row = changed.json()
        assert (row["initiative_bonus"], row["character"], row["player"]) == (4, "Arin le Brave", "Alice B")
        async with app.state.db.sessions() as db:
            person = await db.get(m.Person, row["person_id"])
            participant = await db.scalar(select(m.SessionParticipant).where(m.SessionParticipant.person_id == person.id))
            character = await db.get(m.Character, participant.character_id)
        assert person.display_name == "Alice B" and character.name == "Arin le Brave"
        assert (await bob.patch(url, json={"initiative_bonus": 1})).status_code == 403
        assert (await client.patch(url, json={"initiative_bonus": 1})).json()["initiative_bonus"] == 1  # manager
        assert (await alice.patch(url, json={"initiative_bonus": 999})).status_code == 422
        assert (await alice.patch(url, json={"player": "Bob"})).status_code == 409
        assert (await alice.patch(base + "/roster/inconnu", json={"initiative_bonus": 1})).status_code == 404
        # npcs is the full list: no id means new, an id is kept, what is left out goes.
        saved = (await alice.patch(url, json={"npcs": [{"name": "Rat", "initiative_bonus": 1}, {"name": "Loup"}]})).json()
        assert [npc["name"] for npc in saved["npcs"]] == ["Rat", "Loup"] and all(npc["id"] for npc in saved["npcs"])
        kept = saved["npcs"][0]
        again = (await alice.patch(url, json={"npcs": [{**kept, "initiative_bonus": 7}]})).json()["npcs"]
        assert again == [{**kept, "initiative_bonus": 7}]
        # One GM per table, as for prepared seats.
        assert (await alice.patch(url, json={"role": "gm"})).json()["role"] == "gm"
        other = await member(client, base, "Bob")
        assert (await client.patch(base + f"/roster/{other['seat_id']}", json={"role": "gm"})).status_code == 409
        events = (await client.get(base + "/events?limit=1000")).json()
        changes = [event["payload"] for event in events if event["event_type"] == "roster.changed"]
        assert changes and not any(value is not None for payload in changes for value in payload.values())
    finally:
        await alice.aclose()
        await bob.aclose()


async def test_running_a_table_does_not_make_the_admin_its_gm(app, client):
    _, base, _ = await open_table(client)
    rows = (await client.get(base + "/roster")).json()["members"]
    admin = next(row for row in rows if row["is_manager"])
    assert admin["role"] == "player"


async def test_manager_row_can_be_edited_by_its_person_only(app, client):
    _, base, token = await open_table(client)
    alice = phone(app)
    try:
        await claim(alice, token, player="Alice")
        owner = await member(client, base, "MJ")
        url = base + f"/roster/{owner['seat_id']}"
        assert (await alice.patch(url, json={"initiative_bonus": 3})).status_code == 403
        assert (await client.patch(url, json={"initiative_bonus": 3, "npcs": [{"name": "Ombre"}]})).json()["initiative_bonus"] == 3
    finally:
        await alice.aclose()


async def test_a_new_persona_can_bring_its_saves(app, client):
    _, session_id = await lobby(client)
    base = f"/api/v1/sessions/{session_id}"
    token = (await client.post(base + "/seat-link")).json()["url"].split("#", 1)[1]

    async def join(browser, **body):
        return await browser.post("/api/v1/seat-invite/claim", json={"token": token, "consents": CONSENTS, **body})

    async with phone(app) as alice, phone(app) as bob, phone(app) as other, phone(app) as late:
        filled = await join(alice, player="Alice", initiative_bonus=2, saves={"str": 3, "dex": -1})
        assert filled.status_code == 200, filled.text
        seen = await member(client, base, "Alice")
        assert seen["saves"] == {"str": 3, "dex": -1, "con": None, "int": None, "wis": None, "cha": None}
        assert seen["initiative_bonus"] == 2
        for saves in (None, {}, {"str": None}):
            joined = await join(bob, player="Bob", initiative_bonus=0, **({} if saves is None else {"saves": saves}))
            assert joined.status_code == 200, joined.text
            assert (await member(client, base, "Bob"))["saves"] is None  # shown as "non renseignés"
        # Same bounds and same checks as PATCH roster, with nothing left behind.
        for saves, detail in (({"str": 31}, "nombre entier"), ({"dex": -21}, "nombre entier"), ({"con": 1.5}, "nombre entier"),
                              ({"wis": "2"}, "nombre entier"), ({"cha": True}, "nombre entier"), ({"luck": 1}, "inconnu")):
            refused = await join(other, player="Carole", saves=saves)
            assert refused.status_code == 422 and detail in refused.json()["detail"]
        assert "Carole" not in {row["player"] for row in (await client.get(base + "/roster")).json()["members"]}
        # Typing the name of a persona, or taking it back, does not touch its sheet.
        await join(late, player="Alice", saves={"str": 9})
        await join(late, seat_id=filled.json()["seat"]["id"], saves={"str": 9})
        assert (await member(client, base, "Alice"))["saves"]["str"] == 3


async def test_saves_and_npcs_are_visible_to_their_owner_the_gm_and_managers_only(app, client):
    _, base, token = await open_table(client)
    alice, bob, carole = phone(app), phone(app), phone(app)
    try:
        seat = (await claim(alice, token, player="Alice"))["seat"]
        await claim(bob, token, player="Bob")
        gm_seat = (await claim(carole, token, player="Carole", role="gm"))["seat"]
        saved = await alice.patch(base + f"/roster/{seat['id']}", json={"saves": {"str": 3, "dex": -1}})
        assert saved.status_code == 200, saved.text
        assert saved.json()["saves"] == {"str": 3, "dex": -1, "con": None, "int": None, "wis": None, "cha": None}
        merged = (await alice.patch(base + f"/roster/{seat['id']}", json={"saves": {"wis": 2, "dex": None}})).json()
        assert (merged["saves"]["str"], merged["saves"]["dex"], merged["saves"]["wis"]) == (3, None, 2)
        await carole.patch(base + f"/roster/{gm_seat['id']}", json={"npcs": [{"name": "Espion", "initiative_bonus": 2}],
                                                                    "saves": {"cha": 5}})

        # Own seat, and the GM and manager reading others.
        assert (await member(alice, base, "Alice"))["saves"]["str"] == 3
        assert (await member(carole, base, "Alice"))["saves"]["str"] == 3
        assert (await member(client, base, "Alice"))["saves"]["str"] == 3
        assert (await member(client, base, "Carole"))["npcs"][0]["name"] == "Espion"
        # Another player reads neither.
        assert (await member(bob, base, "Alice"))["saves"] is None
        hidden = await member(bob, base, "Carole")
        assert hidden["npcs"] == [] and hidden["saves"] is None
        assert "Espion" not in (await bob.get(base + "/roster")).text
        assert (await member(alice, base, "Carole"))["npcs"] == []
        # /init still reveals the names to everybody.
        import uuid
        rolled = (await bob.post(base + "/chat", json={"client_id": str(uuid.uuid4()), "body": "/init"})).json()
        assert "Espion" in {row["name"] for row in rolled["messages"][0]["data"]["order"]}
        # A member never set: null, and a companion counts as the caller's own seat.
        assert (await member(bob, base, "Bob"))["saves"] is None
        companion = (await claim(bob, token, player="Dan", add_to_phone=True))["seat"]
        await client.patch(base + f"/roster/{companion['id']}", json={"saves": {"con": 1}})
        assert (await member(bob, base, "Dan"))["saves"]["con"] == 1
        assert (await member(alice, base, "Dan"))["saves"] is None
        assert (await bob.patch(base + f"/roster/{companion['id']}", json={"saves": {"con": 2}})).json()["saves"]["con"] == 2
        # Same rights as the other fields, and the reply obeys the same rule.
        assert (await bob.patch(base + f"/roster/{seat['id']}", json={"saves": {"str": 9}})).status_code == 403
        for bad in ({"str": 31}, {"str": -21}, {"dex": 1.5}, {"dex": "3"}, {"dex": True}, {"luck": 1}):
            refused = await alice.patch(base + f"/roster/{seat['id']}", json={"saves": bad})
            assert refused.status_code == 422 and isinstance(refused.json()["detail"], str), refused.text
            assert "sauvegarde" in refused.json()["detail"]
    finally:
        for browser in (alice, bob, carole):
            await browser.aclose()


async def test_taking_back_a_held_persona_adds_a_connection_and_keeps_voice_and_consents(app, client):
    session_id, base, token = await open_table(client)
    old, new = phone(app), phone(app)
    try:
        held = await claim(old, token, player="Alice", character="Arin")
        person = held["person"]["id"]
        await enroll(old, session_id)
        async with app.state.db.sessions() as db:
            profile = await db.scalar(select(m.VoiceProfile.id).where(m.VoiceProfile.person_id == person))
            consents = set((await db.scalars(select(m.Consent.id).where(m.Consent.person_id == person))).all())
        peek = (await new.post("/api/v1/seat-invite/peek", json={"token": token})).json()
        assert [(seat["player"], seat["voice_ready"], seat["claimed"]) for seat in peek["seats"]] == [("Alice", True, True)]

        # No consents and no resume code: the valid link is enough.
        reply = await new.post("/api/v1/seat-invite/claim", json={"token": token, "seat_id": held["seat"]["id"]})
        assert reply.status_code == 200, reply.text
        data = reply.json()
        assert data["person"]["id"] == person and data["companion"] is False and data["seat"]["voice_ready"] is True
        assert (await new.get("/api/v1/me")).json()["person"]["id"] == person
        assert (await old.get("/api/v1/me")).json()["person"]["id"] == person  # still connected
        async with app.state.db.sessions() as db:
            assert await db.scalar(select(m.VoiceProfile.id).where(m.VoiceProfile.person_id == person)) == profile
            assert set((await db.scalars(select(m.Consent.id).where(m.Consent.person_id == person))).all()) == consents
        roster = (await new.get(base + "/roster")).json()
        assert roster["me"] == person and [row["player"] for row in roster["members"] if row["player"] != "MJ"] == ["Alice"]
        assert (await member(new, base, "Alice"))["voice_ready"] is True

        # The first device claiming again changes nothing.
        assert (await claim(old, token, seat_id=held["seat"]["id"]))["person"]["id"] == person
        assert (await new.get("/api/v1/me")).status_code == 200
    finally:
        await old.aclose()
        await new.aclose()


async def test_a_typed_known_name_gets_the_seat_back_instead_of_a_duplicate(app, client):
    session_id, base, token = await open_table(client)
    first, second, third = phone(app), phone(app), phone(app)
    try:
        held = await claim(first, token, player="Élodie", character="Arin")
        await enroll(first, session_id)
        # Player name, whatever the case and spacing, even when the table is closed to newcomers.
        async with app.state.db.sessions() as db:
            session = await db.get(m.Session, session_id)
            session.settings_json = {**session.settings_json, "seats_closed": True}
            await db.commit()
        again = await claim(second, token, player="  élodie ")
        assert again["person"]["id"] == held["person"]["id"] and again["seat"]["voice_ready"] is True
        # Typing the character name is the same person.
        assert (await claim(third, token, player="ARIN"))["person"]["id"] == held["person"]["id"]
        assert (await claim(first, token, player="Quelqu'un", character="arin"))["person"]["id"] == held["person"]["id"]
        assert len((await client.get(base + "/seats")).json()["seats"]) == 1
    finally:
        for browser in (first, second, third):
            await browser.aclose()


async def test_gm_flag_and_bonus_at_onboarding_and_one_gm_per_table(app, client):
    _, base, token = await open_table(client)
    first, second = phone(app), phone(app)
    try:
        seat = (await claim(first, token, player="Carole", role="gm", initiative_bonus=-1))["seat"]
        assert seat["role"] == "gm" and seat["initiative_bonus"] == -1
        assert (await member(first, base, "Carole"))["role"] == "gm"
        await claim(second, token, 409, player="Dan", role="gm")
        await claim(second, token, 422, player="Dan", initiative_bonus=999)
    finally:
        await first.aclose()
        await second.aclose()


async def test_guest_taking_a_persona_switches_this_device_and_nobody_is_disconnected(app, client):
    _, base, token = await open_table(client)
    shared, other = phone(app), phone(app)
    try:
        alice = await claim(shared, token, player="Alice")
        bob = await claim(shared, token, player="Bob")
        assert bob["companion"] is True
        carole = await claim(other, token, player="Carole")
        # This device had Carole: it now is Alice, as the shared phone still is.
        taken = await claim(other, token, seat_id=alice["seat"]["id"])
        assert taken["companion"] is False
        assert (await other.get("/api/v1/me")).json()["person"]["id"] == alice["person"]["id"]
        assert (await shared.get("/api/v1/me")).json()["person"]["id"] == alice["person"]["id"]
        assert {p["player"] for p in (await other.get(f"{base}/phone")).json()["players"]} == {"Alice", "Bob"}
        assert await member(other, base, "Carole") is not None
        # A companion and an abandoned persona stay open to anyone.
        fresh = phone(app)
        try:
            assert (await claim(fresh, token, seat_id=bob["seat"]["id"]))["person"]["id"] == bob["person"]["id"]
            assert (await claim(fresh, token, seat_id=carole["seat"]["id"]))["person"]["id"] == carole["person"]["id"]
        finally:
            await fresh.aclose()
    finally:
        await shared.aclose()
        await other.aclose()


async def test_an_account_persona_cannot_be_taken_and_grants_no_rights(app, client):
    session_id, base, token = await open_table(client)
    stranger = phone(app)
    try:
        own = await claim(client, token, player="Robin")
        assert own["companion"] is False
        refused = await claim(stranger, token, 409, seat_id=own["seat"]["id"])
        assert "compte" in refused["detail"]
        await claim(stranger, token, 409, player="Robin")
        await claim(stranger, token, player="Dan")
        await claim(stranger, token, 409, seat_id=own["seat"]["id"], add_to_phone=True)
        assert (await stranger.get(base + "/roster")).json()["manager"] is False
        assert (await client.get(base + "/roster")).json()["manager"] is True
    finally:
        await stranger.aclose()


async def test_account_taking_a_guest_persona_keeps_its_login_and_speaks_as_it(app, client):
    session_id, base, token = await open_table(client)
    mobile = phone(app)
    try:
        held = await claim(mobile, token, player="Robin", character="Arin")
        await enroll(mobile, session_id)
        owner_id = (await client.get("/api/v1/me")).json()["person"]["id"]
        taken = await claim(client, token, seat_id=held["seat"]["id"])
        assert taken["companion"] is True
        assert (await client.get("/api/v1/me")).json()["person"]["id"] == owner_id
        assert (await mobile.get("/api/v1/me")).json()["person"]["id"] == held["person"]["id"]
        roster = (await client.get(base + "/roster")).json()
        assert roster["me"] == held["person"]["id"] and roster["manager"] is True
        assert [row["player"] for row in roster["members"]] == ["Robin"]  # no second row for the same human
        assert roster["members"][0]["is_manager"] is True and roster["members"][0]["voice_ready"] is True
        import uuid
        said = await client.post(base + "/chat", json={"client_id": str(uuid.uuid4()), "body": "salut"})
        assert said.json()["messages"][0]["sender_person_id"] == held["person"]["id"]
    finally:
        await mobile.aclose()


async def test_account_taking_a_persona_gives_its_own_consents_for_its_microphone(app, client):
    _, base, token = await open_table(client)
    guest = phone(app)
    joined = await claim(guest, token, player="Bob", character="Grimm")
    await client.post("/api/v1/seat-invite/claim", json={"token": token, "seat_id": joined["seat"]["id"], "consents": CONSENTS})
    own = (await client.get(base)).json()["own_participant_id"]
    device = (await client.post(base + "/devices", json={"name": "PC", "participant_ids": [own]})).json()
    ready = await client.patch(f"{base}/devices/{device['id']}", json={"status": "READY"})
    assert ready.status_code == 200, ready.text


async def test_account_taking_a_persona_is_covered_by_the_paper_too(app, client):
    _, base, token = await open_table(client)
    guest = phone(app)
    joined = await claim(guest, token, player="Bob")
    await client.post("/api/v1/seat-invite/claim", json={"token": token, "seat_id": joined["seat"]["id"], "consents": []})
    own = (await client.get(base)).json()["own_participant_id"]
    device = (await client.post(base + "/devices", json={"name": "PC", "participant_ids": [own]})).json()
    assert (await client.patch(f"{base}/devices/{device['id']}", json={"status": "READY"})).status_code == 200


async def test_add_to_phone_new_persona_under_a_seated_caller(app, client):
    session_id, base, token = await open_table(client)
    device = phone(app)
    try:
        alice = await claim(device, token, player="Alice")
        cookie = device.cookies["db_session"]
        added = await claim(device, token, player="Bob", add_to_phone=True)
        assert added["companion"] is True and added["person"]["id"] != alice["person"]["id"]
        assert device.cookies["db_session"] == cookie
        assert (await device.get("/api/v1/me")).json()["person"]["id"] == alice["person"]["id"]
        assert (await device.get(base + "/roster")).json()["me"] == alice["person"]["id"]
        await enroll(device, session_id, as_person=added["person"]["id"])
        state = (await device.get(base + "/phone")).json()
        assert {(row["player"], row["voice_enrolled"]) for row in state["players"]} == {("Alice", False), ("Bob", True)}
    finally:
        await device.aclose()


async def test_add_to_phone_under_an_owner_without_a_seat_keeps_them_out_of_the_speakers(app, client):
    session_id, base, token = await open_table(client)
    owner_id = (await client.get("/api/v1/me")).json()["person"]["id"]
    cookie = client.cookies["db_session"]
    added = await claim(client, token, player="Bob", character="Brakka", add_to_phone=True)
    assert added["companion"] is True and added["person"]["id"] != owner_id
    assert client.cookies["db_session"] == cookie
    await enroll(client, session_id, as_person=added["person"]["id"])
    state = (await client.get(base + "/phone")).json()
    assert [(row["player"], row["voice_enrolled"]) for row in state["players"]] == [("Bob", True)]
    roster = (await client.get(base + "/roster")).json()
    assert roster["me"] == owner_id  # keeps its identity: it does not speak as Bob
    rows = {row["player"]: row for row in roster["members"]}
    assert set(rows) == {"MJ", "Bob"}
    assert rows["Bob"]["is_manager"] is False and rows["MJ"]["is_manager"] is True
    # The account took no seat, and the worker hears about Bob only.
    seats = (await client.get(base + "/seats")).json()["seats"]
    assert [seat["person_id"] for seat in seats] == [added["person"]["id"]]
    async with app.state.db.sessions() as db:
        speakers = await session_roster(db, session_id)
    assert [row["person_id"] for row in speakers] == [added["person"]["id"]]


async def test_add_to_phone_brings_an_existing_persona_with_its_voice(app, client):
    session_id, base, token = await open_table(client)
    old, device = phone(app), phone(app)
    try:
        bob = await claim(old, token, player="Bob")
        await enroll(old, session_id)
        alice = await claim(device, token, player="Alice")
        cookie = device.cookies["db_session"]
        moved = await claim(device, token, seat_id=bob["seat"]["id"], add_to_phone=True)
        assert moved["companion"] is True and moved["person"]["id"] == bob["person"]["id"]
        assert moved["seat"]["voice_ready"] is True
        assert device.cookies["db_session"] == cookie
        assert (await device.get("/api/v1/me")).json()["person"]["id"] == alice["person"]["id"]
        assert (await old.get("/api/v1/me")).json()["person"]["id"] == bob["person"]["id"]  # stays connected
        assert {row["player"] for row in (await device.get(base + "/phone")).json()["players"]} == {"Alice", "Bob"}
        await enroll(device, session_id, as_person=bob["person"]["id"])  # usable through this phone
        # Same flow under an owner without a seat. A seat has one holder: it goes to the latest phone.
        back = await claim(client, token, seat_id=bob["seat"]["id"], add_to_phone=True)
        assert back["seat"]["voice_ready"] is True
        assert (await client.get(base + "/roster")).json()["me"] != bob["person"]["id"]
        assert {row["player"] for row in (await device.get(base + "/phone")).json()["players"]} == {"Alice"}
        await enroll(client, session_id, as_person=bob["person"]["id"])
    finally:
        await old.aclose()
        await device.aclose()


async def test_add_to_phone_needs_a_caller_of_this_lobby(app, client):
    _, base, token = await open_table(client)
    nobody = phone(app)
    try:
        await claim(nobody, token, 409, player="Bob", add_to_phone=True)
        assert (await nobody.post("/api/v1/seat-invite/peek", json={"token": token})).json()["seats"] == []
    finally:
        await nobody.aclose()


async def test_owner_takes_a_new_seat_keeps_the_account_and_leaves_with_the_voice(app, client):
    session_id, base, token = await open_table(client)
    owner_id = (await client.get("/api/v1/me")).json()["person"]["id"]
    cookie = client.cookies["db_session"]
    seat = (await claim(client, token, player="Robin", character="Arin", initiative_bonus=1))
    assert seat["person"]["id"] == owner_id and seat["companion"] is False
    assert client.cookies["db_session"] == cookie
    await enroll(client, session_id)
    roster = (await client.get(base + "/roster")).json()
    assert roster["me"] == owner_id and roster["manager"] is True
    assert [(row["player"], row["is_manager"], row["voice_ready"]) for row in roster["members"]] == [("Robin", True, True)]
    async with app.state.db.sessions() as db:
        assert [row["person_id"] for row in await session_roster(db, session_id)] == [owner_id]

    left = await client.post(base + f"/seats/{seat['seat']['id']}/leave")
    assert left.status_code == 200, left.text
    assert (await client.get("/api/v1/me")).json()["person"]["id"] == owner_id
    state = await client.get(base)
    assert state.json()["can_manage"] is True and state.json()["own_participant_id"]
    async with app.state.db.sessions() as db:
        assert await session_roster(db, session_id) == []  # no longer a speaker
    assert await voice_of(app, owner_id) is not None
    roster = (await client.get(base + "/roster")).json()["members"]
    assert [(row["player"], row["character"], row["seat_id"].startswith("p-")) for row in roster] == [("MJ", None, True)]
    # Sitting down again finds the same voice.
    back = await claim(client, token, player="Robin")
    assert back["seat"]["voice_ready"] is True and back["person"]["id"] == owner_id


async def test_owner_takes_back_a_persona_and_leaves_it_with_its_voice(app, client):
    session_id, base, token = await open_table(client)
    owner_id = (await client.get("/api/v1/me")).json()["person"]["id"]
    mobile = phone(app)
    try:
        held = await claim(mobile, token, player="Bob")
        await enroll(mobile, session_id)
        await claim(client, token, seat_id=held["seat"]["id"])
        assert (await client.get(base + "/roster")).json()["me"] == held["person"]["id"]
        assert (await client.post(base + f"/seats/{held['seat']['id']}/leave")).status_code == 200
        roster = (await client.get(base + "/roster")).json()
        assert roster["me"] == owner_id and roster["manager"] is True
        assert {row["player"] for row in roster["members"]} == {"MJ", "Bob"}
        assert (await member(client, base, "Bob"))["voice_ready"] is True
        assert (await mobile.get("/api/v1/me")).json()["person"]["id"] == held["person"]["id"]
    finally:
        await mobile.aclose()


async def test_leave_rights_and_a_guest_leaving_only_disconnects_this_device(app, client):
    session_id, base, token = await open_table(client)
    first, second, stranger = phone(app), phone(app), phone(app)
    try:
        alice = await claim(first, token, player="Alice")
        await enroll(first, session_id)
        await claim(second, token, seat_id=alice["seat"]["id"])
        await claim(stranger, token, player="Dan")
        url = base + f"/seats/{alice['seat']['id']}/leave"
        assert (await stranger.post(url)).status_code == 403
        assert (await first.post(base + "/seats/inconnu/leave")).status_code == 404
        assert (await first.post(url)).status_code == 200
        assert (await first.get("/api/v1/me")).status_code == 401
        assert (await second.get("/api/v1/me")).json()["person"]["id"] == alice["person"]["id"]
        assert (await member(second, base, "Alice"))["voice_ready"] is True
        # Still seated, so the retention keeps the voice.
        await age(app, alice["person"]["id"])
        await purge(app)
        assert await voice_of(app, alice["person"]["id"]) is not None
    finally:
        for browser in (first, second, stranger):
            await browser.aclose()


async def test_owner_running_a_mic_is_no_fallback_speaker_until_seated(app, client):
    session_id, _, token = await open_table(client)
    device_id = await prepare(client, session_id)
    socket_view = SimpleNamespace(app=app, headers={})
    hello = await worker_hello(socket_view, session_id, device_id, None)
    assert hello["owner_person_id"] is None and hello["roster"] == []
    owner = await claim(client, token, player="Robin")
    hello = await worker_hello(socket_view, session_id, device_id, None)
    assert hello["owner_person_id"] == owner["person"]["id"]
    assert [row["person_id"] for row in hello["roster"]] == [owner["person"]["id"]]


async def age(app, person_id, *, hours=48):
    async with app.state.db.sessions() as db:
        person = await db.get(m.Person, person_id)
        person.created_at = now() - timedelta(hours=hours)
        profile = await db.scalar(select(m.VoiceProfile).where(m.VoiceProfile.person_id == person_id))
        if profile is not None:
            profile.expires_at = now() - timedelta(hours=1)
        await db.commit()


async def purge(app):
    async with app.state.db.sessions() as db:
        await purge_expired(db, 24)


async def voice_of(app, person_id):
    async with app.state.db.sessions() as db:
        return await db.scalar(select(m.VoiceProfile).where(m.VoiceProfile.person_id == person_id))


async def commands(app):
    async with app.state.db.sessions() as db:
        return [row["person_id"] for row in (await db.scalars(select(m.WorkerCommand.payload_json))).all()
                if row.get("action") == "revoke_person"]


async def test_seated_guest_keeps_the_voice_past_the_guest_ttl_and_can_be_taken_back(app, client):
    session_id, base, token = await open_table(client)
    first, later = phone(app), phone(app)
    try:
        held = await claim(first, token, player="Alice")
        person = held["person"]["id"]
        await enroll(first, session_id)
        await age(app, person)
        await purge(app)
        profile = await voice_of(app, person)
        assert profile is not None
        assert profile.expires_at.replace(tzinfo=None) > now().replace(tzinfo=None) + timedelta(hours=23)
        assert await commands(app) == [] or person not in await commands(app)
        again = await claim(later, token, seat_id=held["seat"]["id"])
        assert again["seat"]["voice_ready"] is True
        assert (await member(later, base, "Alice"))["voice_ready"] is True
    finally:
        await first.aclose()
        await later.aclose()


async def test_voice_stays_kept_in_a_stopped_lobby(app, client):
    session_id, base, token = await open_table(client)
    device_id = await prepare(client, session_id)
    assert device_id
    first = phone(app)
    try:
        person = (await claim(first, token, player="Alice"))["person"]["id"]
        await enroll(first, session_id)
        assert (await client.post(base + "/start")).status_code == 200
        assert (await client.post(base + "/stop")).status_code == 200
        await age(app, person)
        await purge(app)
        assert await voice_of(app, person) is not None
        assert person not in await commands(app)
        assert (await first.post("/api/v1/seat-invite/peek", json={"token": token})).status_code == 200
    finally:
        await first.aclose()


async def test_released_seat_is_no_longer_protected(app, client):
    session_id, base, token = await open_table(client)
    first = phone(app)
    try:
        held = await claim(first, token, player="Alice")
        person = held["person"]["id"]
        await enroll(first, session_id)
        assert (await client.post(base + f"/seats/{held['seat']['id']}/release")).status_code == 200
        await age(app, person)
        await purge(app)
        assert await voice_of(app, person) is None
    finally:
        await first.aclose()


async def test_guest_outside_any_seat_is_purged_after_the_ttl(app, client):
    _, session_id = await lobby(client)
    async with app.state.db.sessions() as db:
        person = m.Person(display_name="Invité", is_ephemeral=True, owner_session_id=session_id)
        db.add(person)
        await db.flush()
        consent = m.Consent(person_id=person.id, scope="voiceprint", legal_text_hash="a" * 64)
        db.add(consent)
        await db.flush()
        db.add(m.VoiceProfile(person_id=person.id, consent_id=consent.id, model_id="fixture",
                              embedding_ciphertext=b"x", expires_at=now() + timedelta(hours=1)))
        await db.commit()
        person_id = person.id
    await age(app, person_id, hours=30)
    await purge(app)
    assert await voice_of(app, person_id) is None


async def test_withdrawal_and_erasure_beat_the_seat_protection(app, client):
    session_id, base, token = await open_table(client)
    first, second = phone(app), phone(app)
    try:
        alice = (await claim(first, token, player="Alice"))["person"]["id"]
        await enroll(first, session_id)
        withdrawn = await first.post("/api/v1/consents", json={"scope": "voiceprint", "granted": False})
        assert withdrawn.status_code == 200
        await age(app, alice)
        await purge(app)
        assert await voice_of(app, alice) is None
        assert (await member(first, base, "Alice"))["voice_ready"] is False

        bob = await claim(second, token, player="Bob")
        await enroll(second, session_id)
        assert (await second.request("DELETE", "/api/v1/me", json={"confirmation": "SUPPRIMER"})).status_code == 204
        await purge(app)
        assert await voice_of(app, bob["person"]["id"]) is None
        # Nothing to take back: the seat left with the person.
        assert await member(first, base, "Bob") is None
        assert all(seat["player"] != "Bob" for seat in (await first.post(
            "/api/v1/seat-invite/peek", json={"token": token})).json()["seats"])
    finally:
        await first.aclose()
        await second.aclose()


async def test_several_connections_of_the_admin_disturb_nothing(app, client):
    _, session_id = await lobby(client)
    device_id = await prepare(client, session_id)
    base = f"/api/v1/sessions/{session_id}"
    assert (await client.post(base + "/start")).status_code == 200
    link = (await client.post(base + "/admin-link")).json()["url"].split("#", 1)[1]
    sid, secret_token = link.split(".")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
    running = asyncio.create_task(server.serve(sockets=[sock]))

    def url(kind, ticket):
        return f"ws://127.0.0.1:{port}/ws/v1/sessions/{session_id}/{kind}?ticket={ticket}"

    async def ticket(browser, **body):
        return (await browser.post(base + "/tickets", json=body)).json()["ticket"]

    async def roster_events():
        events = (await client.get(base + "/events?limit=1000")).json()
        return sum(event["event_type"] == "roster.changed" for event in events)

    second = phone(app)
    try:
        async with asyncio.timeout(3):
            while not server.started:
                await asyncio.sleep(0.01)
        first_events = await websockets.connect(url("events", await ticket(client, purpose="events")), origin="http://test")
        audio = await websockets.connect(url("audio", await ticket(client, purpose="audio", device_id=device_id)),
                                         origin="http://test")
        assert json.loads(await audio.recv())["type"] == "hello"
        before = await member(client, base, "MJ")
        assert (before["online"], before["mic"]) == (True, "on")
        members_before = (await client.get(base + "/roster")).json()["members"]
        assert len(members_before) == 1
        changes_before = await roster_events()

        # Same link on another device, and a second tab of the first browser.
        assert (await second.post("/api/v1/admin-link/redeem", json={"session_id": sid, "token": secret_token})).status_code == 200
        tab = await websockets.connect(url("events", await ticket(client, purpose="events")), origin="http://test")
        other_device = await websockets.connect(url("events", await ticket(second, purpose="events")), origin="http://test")
        await asyncio.sleep(0.1)

        # The microphone of the first connection cannot be grabbed: the newcomer is the one refused.
        for browser in (client, second):
            async with websockets.connect(url("audio", await ticket(browser, purpose="audio", device_id=device_id)),
                                          origin="http://test") as grabbing:
                with pytest.raises(websockets.ConnectionClosed):
                    await grabbing.recv()
                assert grabbing.close_code == 4409  # a real code: the client knows to stop, not retry
        assert device_id in app.state.audio_devices
        await audio.send(json.dumps({"type": "sync", "id": "still-here", "client_send": time() * 1000}))
        assert json.loads(await audio.recv())["type"] == "sync"
        async with app.state.db.sessions() as db:
            assert (await db.get(m.CaptureDevice, device_id)).status in {"READY", "CONNECTED"}

        # One person, one member: no phantom row, no state flip, no noise for the others.
        assert (await second.get(base + "/roster")).json()["members"] == members_before
        assert (await client.get(base + "/roster")).json()["me"] == (await second.get(base + "/roster")).json()["me"]
        assert await roster_events() == changes_before
        async with app.state.db.sessions() as db:
            assert len((await db.scalars(select(m.CaptureDevice).where(m.CaptureDevice.session_id == session_id))).all()) == 1

        # Closing the extra connections changes nothing either.
        await tab.close()
        await other_device.close()
        await asyncio.sleep(0.8)
        after = await member(client, base, "MJ")
        assert (after["online"], after["mic"]) == (True, "on")
        await audio.close()
        await first_events.close()
        async with asyncio.timeout(4):
            while (await member(client, base, "MJ"))["online"] or (await member(client, base, "MJ"))["mic"] != "off":
                await asyncio.sleep(0.05)
    finally:
        await second.aclose()
        server.should_exit = True
        await asyncio.wait_for(running, 10)


def test_lobby_chat_migration_runs_on_sqlite_with_existing_data(tmp_path):
    database = tmp_path / "state.db"
    env = {**os.environ, "APP_MODE": "test", "DATABASE_URL": f"sqlite+aiosqlite:///{database}",
           "PYTHONPATH": os.pathsep.join(str(ROOT / path) for path in ("apps/api", "packages/contracts", "packages/knowledge"))}

    def alembic(*arguments):
        done = subprocess.run([sys.executable, "-m", "alembic", "-c", "apps/api/alembic.ini", *arguments],
                              cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stderr[-2000:]

    import sqlite3

    alembic("upgrade", "d9e4b1c2aaaa")
    with sqlite3.connect(database) as connection:
        stamp = "2026-11-05 10:00:00.000000"
        # Ids as production stores them: 32 hex digits, no dashes.
        user, campaign, session, person = ("a" * 32, "b" * 32, "c" * 32, "d" * 32)
        connection.execute("INSERT INTO users (id, created_at, updated_at, email, password_hash, is_active, is_admin) "
                           "VALUES (?, ?, ?, 'a@b.c', 'x', 1, 0)", (user, stamp, stamp))
        connection.execute("INSERT INTO campaigns (id, created_at, updated_at, owner_user_id, name, settings_json) "
                           "VALUES (?, ?, ?, ?, 'C', '{}')", (campaign, stamp, stamp, user))
        connection.execute("INSERT INTO sessions (id, created_at, updated_at, campaign_id, title, status, settings_json, version, "
                           "event_seq) VALUES (?, ?, ?, ?, 'S', 'DRAFT', '{}', 1, 0)", (session, stamp, stamp, campaign))
        connection.execute("INSERT INTO persons (id, created_at, updated_at, display_name, is_ephemeral) "
                           "VALUES (?, ?, ?, 'P', 0)", (person, stamp, stamp))
    alembic("upgrade", "head")
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT count(*) FROM sessions").fetchone() == (1,)
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("INSERT INTO chat_messages (id, created_at, updated_at, session_id, seq, kind, is_public, "
                           "sender_person_id, body, data_json) VALUES (?, ?, ?, ?, 1, 'say', 1, ?, 'x', '{}')",
                           ("e" * 32, stamp, stamp, session, person))
        connection.execute("INSERT INTO chat_recipients (message_id, person_id, name) VALUES (?, ?, 'P')", ("e" * 32, person))
        indexes = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        assert {"ix_chat_messages_session_id", "ix_chat_recipients_person_id"} <= indexes
        columns = {row[1] for row in connection.execute("PRAGMA table_info(chat_messages)")}
    assert columns == {column.name for column in m.ChatMessage.__table__.columns}
    alembic("downgrade", "-1")
    alembic("upgrade", "head")
    assert text("SELECT 1") is not None
