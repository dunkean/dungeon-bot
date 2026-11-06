"""Lobby events in everyone's chat, what the roster says about each connection, and the stream cut."""
import httpx
import pytest
from conftest import Browser, lobby, prepare
from dungeonbot import models as m
from dungeonbot.lobby_events import MIC_OFF_SETTLE_SECONDS, OFFLINE_SETTLE_SECONDS, LobbyWatch
from dungeonbot.roster import client_kind
from sqlalchemy import select

DESKTOP = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/142.0 Safari/537.36"
ANDROID = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/142.0 Mobile Safari/537.36"


def phone(app):
    return Browser(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def open_table(client):
    _, session_id = await lobby(client)
    base = f"/api/v1/sessions/{session_id}"
    token = (await client.post(base + "/seat-link")).json()["url"].split("#", 1)[1]
    return session_id, base, token


async def claim(browser, token, **fields):
    reply = await browser.post("/api/v1/seat-invite/claim", json={"token": token, **fields})
    assert reply.status_code == 200, reply.text
    return reply.json()


async def lines(browser, base):
    messages = (await browser.get(base + "/chat")).json()["messages"]
    return [message["body"] for message in messages if message["kind"] == "system"]


async def member(browser, base, name):
    rows = (await browser.get(base + "/roster")).json()["members"]
    return next(row for row in rows if row["player"] == name)


def test_client_kind():
    assert client_kind(DESKTOP) == "pc"
    assert client_kind(ANDROID) == "phone"
    assert client_kind("okhttp/4.12") == client_kind(None) == "phone"


def test_a_reconnection_within_the_grace_period_says_nothing():
    watch = LobbyWatch()
    key = "online:p"
    assert watch.settled("s", {key: True}, 0) == []  # baseline
    assert watch.settled("s", {key: False}, 1) == []
    assert watch.settled("s", {key: True}, 5) == []
    assert watch.settled("s", {key: True}, 100) == []
    assert watch.settled("s", {key: False}, 200) == []
    assert watch.settled("s", {key: False}, 200 + OFFLINE_SETTLE_SECONDS) == [(key, True, False)]
    assert watch.settled("s", {key: False}, 500) == []


def test_a_new_person_starts_offline_and_a_short_mic_loss_stays_silent():
    watch = LobbyWatch()
    watch.settled("s", {"status": "READY"}, 0)
    assert watch.settled("s", {"status": "READY", "online:p": True, "mic:p": "on"}, 1) == []
    settled = watch.settled("s", {"status": "READY", "online:p": True, "mic:p": "on"}, 3)
    assert settled == [("online:p", False, True), ("mic:p", "off", "on")]
    watch.settled("s", {"status": "READY", "online:p": True, "mic:p": "off"}, 4)
    assert watch.settled("s", {"status": "READY", "online:p": True, "mic:p": "on"}, 4 + MIC_OFF_SETTLE_SECONDS) == []


async def test_events_reach_every_chat_and_the_status_is_told_at_once(app, client):
    session_id, base, token = await open_table(client)
    await claim(client, token, player="Robin")
    alice, bob = phone(app), phone(app)
    try:
        alice_id = (await claim(alice, token, player="Alice"))["person"]["id"]
        await claim(bob, token, player="Bob")
        watch = LobbyWatch()
        app.state.presence.join(session_id, "owner", "pc")
        await watch.tick(app, 0)  # baseline
        app.state.presence.join(session_id, alice_id, "phone")
        await watch.tick(app, 1)
        await watch.tick(app, 3)
        assert "Alice rejoint la table" in await lines(bob, base)
        assert "Alice rejoint la table" in await lines(client, base)
        await prepare(client, session_id)
        await client.post(base + "/start")
        await watch.tick(app, 4)
        await client.post(base + "/pause")
        await watch.tick(app, 5)
        await client.post(base + "/resume")
        await watch.tick(app, 6)
        heard = await lines(bob, base)
        assert heard[-3:] == ["Partie lancée", "Partie en pause : rien n'est enregistré", "Partie reprise"]
        app.state.presence.leave(session_id, alice_id, "phone")
        await watch.tick(app, 7)
        assert "Alice quitte la table" not in await lines(bob, base)
        await watch.tick(app, 7 + OFFLINE_SETTLE_SECONDS)
        assert "Alice quitte la table" in await lines(bob, base)
    finally:
        await alice.aclose()
        await bob.aclose()


async def test_a_line_naming_someone_goes_with_them(app, client):
    session_id, base, token = await open_table(client)
    alice = phone(app)
    try:
        alice_id = (await claim(alice, token, player="Alice"))["person"]["id"]
        watch = LobbyWatch()
        app.state.presence.join(session_id, "owner", "pc")
        await watch.tick(app, 0)
        app.state.presence.join(session_id, alice_id, "phone")
        await watch.tick(app, 1)
        await watch.tick(app, 3)
        async with app.state.db.sessions() as db:
            row = await db.scalar(select(m.ChatMessage).where(m.ChatMessage.body == "Alice rejoint la table"))
        assert row.about_person_id == alice_id and row.kind == "system" and row.is_public
    finally:
        await alice.aclose()


async def test_the_roster_tells_the_connection_of_each_person(app, client):
    session_id, base, token = await open_table(client)
    alice = phone(app)
    try:
        alice_id = (await claim(alice, token, player="Alice"))["person"]["id"]
        await claim(alice, token, player="Bob", add_to_phone=True)
        app.state.presence.join(session_id, alice_id, "phone")
        row = await member(client, base, "Alice")
        assert (row["clients"], row["added"], row["host"], row["mic"]) == (["phone"], False, None, "off")
        added = await member(client, base, "Bob")
        assert (added["clients"], added["added"], added["host"]) == (["phone"], True, "Alice")
        app.state.presence.join(session_id, alice_id, "pc")
        assert (await member(client, base, "Alice"))["clients"] == ["pc", "phone"]
        app.state.presence.leave(session_id, alice_id, "pc")
        assert (await member(client, base, "Alice"))["clients"] == ["phone"]
    finally:
        await alice.aclose()


@pytest.mark.parametrize("states, shown", [(["on", "muted"], "on"), (["cut", "muted"], "cut"), (["muted"], "muted")])
def test_one_recording_device_wins(states, shown):
    from dungeonbot.roster import mic_state

    assert mic_state([{"state": state} for state in states]) == shown
    assert mic_state([]) == "off"


async def test_only_the_manager_cuts_a_stream_and_it_is_said_once(app, client):
    session_id, base, token = await open_table(client)
    await claim(client, token, player="Robin")
    device_id = await prepare(client, session_id)
    alice = phone(app)
    try:
        await claim(alice, token, player="Alice")
        url = f"{base}/devices/{device_id}/cut"
        assert (await alice.post(url, json={"cut": True})).status_code == 403
        app.state.audio_devices.add(device_id)
        app.state.audio_clients[device_id] = "pc"
        assert (await client.post(url, json={"cut": True})).json() == {"id": device_id, "cut": True}
        assert (await client.post(url, json={"cut": True})).status_code == 200
        heard = await lines(alice, base)
        assert heard.count("Flux de Robin (PC) coupé par l'organisateur") == 1
        row = await member(client, base, "Robin")
        assert row["mic"] == "cut" and row["streams"] == [{"device_id": device_id, "client": "pc", "state": "cut"}]
        seen = await member(alice, base, "Robin")
        assert seen["mic"] == "cut" and seen["streams"] == []  # the state for all, the handle for the manager
        await client.post(url, json={"cut": False})
        assert (await member(client, base, "Robin"))["mic"] == "on"
        assert "Flux de Robin (PC) rétabli par l'organisateur" in await lines(alice, base)
        campaign = (await client.post("/api/v1/campaigns", json={"name": "Autre"})).json()["id"]
        other = (await client.post(f"/api/v1/campaigns/{campaign}/sessions", json={"title": "Autre"})).json()["id"]
        assert (await client.post(f"/api/v1/sessions/{other}/devices/{device_id}/cut",
                                  json={"cut": True})).status_code == 404
    finally:
        app.state.audio_devices.discard(device_id)
        await alice.aclose()
