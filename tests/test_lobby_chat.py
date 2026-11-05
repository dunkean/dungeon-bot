"""Lobby chat: visibility, mentions, commands, rule answers and personal data."""
import asyncio
import json
import socket
from uuid import uuid4

import httpx
import pytest
import uvicorn
import websockets
from conftest import Browser, lobby, prepare
from dungeonbot import models as m
from dungeonbot.chat import CommandError, parse_mentions, roll_dice
from dungeonbot.knowledge import claim_job, process_job
from sqlalchemy import select

CONSENTS = ["capture", "voiceprint"]


def phone(app):
    return Browser(transport=httpx.ASGITransport(app=app), base_url="http://test")


class Table:
    """Owner (client) plus three seated phones: Alice, Jean Pierre (GM-less player), Carole (GM)."""

    def __init__(self, app, client):
        self.app, self.client = app, client
        self.phones = {}
        self.ids = {}

    async def __aenter__(self):
        _, self.session = await lobby(self.client)
        self.base = f"/api/v1/sessions/{self.session}"
        await self.client.put(self.base + "/seats", json={"seats": [
            {"player": "Alice", "character": "Arin"},
            {"player": "Jean Pierre", "character": "Le Grand Sage"},
            {"player": "Carole", "role": "gm"},
            {"player": "Jean", "character": "Brakka"},
        ]})
        self.token = (await self.client.post(self.base + "/seat-link")).json()["url"].split("#", 1)[1]
        seats = (await self.client.get(self.base + "/seats")).json()["seats"]
        for name in ("Alice", "Jean Pierre", "Carole"):
            seat = next(row for row in seats if row["player"] == name)
            browser = phone(self.app)
            reply = await browser.post("/api/v1/seat-invite/claim", json={
                "token": self.token, "seat_id": seat["id"], "consents": CONSENTS})
            assert reply.status_code == 200, reply.text
            self.phones[name], self.ids[name] = browser, reply.json()["person"]["id"]
        return self

    async def __aexit__(self, *_):
        for browser in self.phones.values():
            await browser.aclose()

    async def say(self, who, body, status=200):
        browser = self.client if who == "owner" else self.phones[who]
        reply = await browser.post(self.base + "/chat", json={"client_id": str(uuid4()), "body": body})
        assert reply.status_code == status, reply.text
        return reply.json()["messages"][0] if status == 200 else reply.json()

    async def read(self, who):
        browser = self.client if who == "owner" else self.phones[who]
        reply = await browser.get(self.base + "/chat")
        assert reply.status_code == 200, reply.text
        return reply.json()["messages"]


async def test_message_shape_and_cursor(app, client):
    async with Table(app, client) as table:
        first = await table.say("Alice", "Bonjour la table")
        assert set(first) == {"id", "created_at", "kind", "sender_person_id", "sender_name", "recipients", "body", "data"}
        assert (first["kind"], first["sender_name"], first["recipients"]) == ("say", "Alice", [])
        assert first["sender_person_id"] == table.ids["Alice"]
        page = (await table.phones["Carole"].get(table.base + "/chat")).json()
        assert [row["body"] for row in page["messages"]] == ["Bonjour la table"]
        second = await table.say("Carole", "Salut")
        after = (await table.phones["Alice"].get(table.base + f"/chat?after={page['cursor']}")).json()
        assert [row["id"] for row in after["messages"]] == [second["id"]]
        empty = (await table.phones["Alice"].get(table.base + f"/chat?after={after['cursor']}")).json()
        assert empty == {"messages": [], "cursor": after["cursor"]}
        for index in range(4):
            await table.say("Alice", f"ligne {index}")
        latest = (await table.phones["Alice"].get(table.base + "/chat?limit=2")).json()["messages"]
        assert [row["body"] for row in latest] == ["ligne 2", "ligne 3"]  # the latest, oldest first


async def test_post_is_idempotent_on_client_id(app, client):
    async with Table(app, client) as table:
        body = {"client_id": str(uuid4()), "body": "/roll d20"}
        first = await table.phones["Alice"].post(table.base + "/chat", json=body)
        again = await table.phones["Alice"].post(table.base + "/chat", json=body)
        assert first.json() == again.json()
        assert len(await table.read("Alice")) == 1
        # Rule question refused and retried: still one line.
        retried = {"client_id": str(uuid4()), "body": "/aide"}
        await table.phones["Alice"].post(table.base + "/chat", json=retried)
        await table.phones["Alice"].post(table.base + "/chat", json=retried)
        assert len(await table.read("Alice")) == 2


async def test_whisper_is_invisible_to_a_third_person_in_get_ledger_and_export(app, client):
    async with Table(app, client) as table:
        whisper = await table.say("Alice", "@Carole le code est 4242")
        assert whisper["kind"] == "whisper" and whisper["body"] == "le code est 4242"
        assert whisper["recipients"] == [{"person_id": table.ids["Carole"], "name": "Carole"}]
        assert [row["id"] for row in await table.read("Alice")] == [whisper["id"]]
        assert [row["id"] for row in await table.read("Carole")] == [whisper["id"]]
        # Not the third player, and not the manager either.
        assert await table.read("Jean Pierre") == []
        assert await table.read("owner") == []
        for browser in (table.phones["Jean Pierre"], client):
            for path in ("/events?limit=1000", "/snapshot"):
                assert "4242" not in (await browser.get(table.base + path)).text
        assert "4242" not in (await client.get(table.base + "/export?format=json")).text
        events = (await client.get(table.base + "/events?limit=1000")).json()
        chat = [event for event in events if event["event_type"] == "chat.message"]
        # The response model of GET /events adds its null fields; nothing else may travel.
        assert len(chat) == 1
        assert {key: value for key, value in chat[0]["payload"].items() if value is not None} == {"message_id": whisper["id"]}
        async with app.state.db.sessions() as db:
            outbox = (await db.scalars(select(m.OutboxEvent.payload_json))).all()
        assert "4242" not in json.dumps(outbox)


async def test_whisper_never_reaches_the_events_socket_of_a_third_person(app, client):
    async with Table(app, client) as table:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
        running = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(3):
                while not server.started:
                    await asyncio.sleep(0.01)
            third = table.phones["Jean Pierre"]
            ticket = (await third.post(table.base + "/tickets", json={"purpose": "events"})).json()["ticket"]
            url = f"ws://127.0.0.1:{port}/ws/v1/sessions/{table.session}/events?ticket={ticket}"
            async with websockets.connect(url, origin="http://test") as ws:
                whisper = await table.say("Alice", "@Carole le code est 4242")
                raw = []
                async with asyncio.timeout(5):
                    while not any('"chat.message"' in frame for frame in raw):
                        raw.append(await ws.recv())
            assert not any("4242" in frame for frame in raw)
            event = next(json.loads(frame) for frame in raw if '"chat.message"' in frame)
            # What useTimeline.ts checks before accepting an event.
            assert event["schema_version"] == 1 and event["session_id"] == table.session
            assert isinstance(event["session_seq"], int)
            assert event["payload"] == {"message_id": whisper["id"]}
            changed = next(json.loads(frame) for frame in raw if '"roster.changed"' in frame)
            assert changed["payload"] == {}
        finally:
            server.should_exit = True
            await asyncio.wait_for(running, 10)


async def test_whisper_to_several_people_and_names_with_spaces(app, client):
    async with Table(app, client) as table:
        whisper = await table.say("Carole", "@Jean Pierre @alice on se retrouve dehors")
        assert whisper["body"] == "on se retrouve dehors"
        assert {row["name"] for row in whisper["recipients"]} == {"Alice", "Jean Pierre"}
        assert len(await table.read("Alice")) == 1 and len(await table.read("Jean Pierre")) == 1
        # By character name too, whatever the case.
        assert (await table.say("Alice", "@le grand sage psst"))["recipients"][0]["name"] == "Jean Pierre"
        assert (await table.say("Alice", "bonjour @Carole"))["kind"] == "say"  # leading mentions only


def test_mention_parser_takes_the_longest_name():
    members = [
        {"seat_id": "1", "person_id": "a", "player": "Jean", "character": None},
        {"seat_id": "2", "person_id": "b", "player": "Jean Pierre", "character": "Le  Grand Sage"},
        {"seat_id": "3", "person_id": "c", "player": "Élodie", "character": None},
    ]
    assert [row["person_id"] for row in parse_mentions("@Jean Pierre salut", members)[0]] == ["b"]
    assert [row["person_id"] for row in parse_mentions("@Jean salut", members)[0]] == ["a"]
    assert parse_mentions("@jean pierre, salut", members)[1] == "salut"
    assert [row["person_id"] for row in parse_mentions("@LE GRAND SAGE @élodie: ok", members)[0]] == ["b", "c"]
    with pytest.raises(Exception) as refused:
        parse_mentions("@Jeanne salut", members)  # a name, not a prefix of a longer word
    assert refused.value.status_code == 422


async def test_unresolved_mention_is_a_french_422(app, client):
    async with Table(app, client) as table:
        assert "Personne" in (await table.say("Alice", "@Zorglub salut", 422))["detail"]
        # A seat nobody took has no one to read it.
        assert "rejoint" in (await table.say("Alice", "@Brakka salut", 422))["detail"]
        assert (await table.say("Alice", "@Carole", 422))["detail"] == "Écrivez un message"
        assert await table.read("Alice") == []


async def test_owner_without_a_seat_can_be_whispered_and_can_answer(app, client):
    async with Table(app, client) as table:
        whisper = await table.say("Alice", "@MJ une question")
        assert [row["id"] for row in await table.read("owner")] == [whisper["id"]]
        assert (await table.say("owner", "oui ?"))["sender_name"] == "MJ"


async def test_init_rolls_every_seat_and_npc_without_the_initiative_plugin(app, client):
    async with Table(app, client) as table:
        version = (await client.get(table.base)).json()["version"]
        disabled = await client.patch(table.base + "/plugins",
                                      json={"expected_version": version, "enabled": {"initiative": False}})
        assert disabled.status_code == 200, disabled.text
        seats = (await client.get(table.base + "/roster")).json()["members"]
        alice = next(row for row in seats if row["player"] == "Alice")
        await table.phones["Alice"].patch(table.base + f"/roster/{alice['seat_id']}", json={"initiative_bonus": 5})
        await table.say("Carole", "/pnj Chef Gobelin +3")
        message = await table.say("Jean Pierre", "/init")
        assert message["kind"] == "init"
        order = message["data"]["order"]
        assert {row["name"] for row in order} == {"Arin", "Le Grand Sage", "Carole", "Chef Gobelin"}
        assert [row["total"] for row in order] == sorted((row["total"] for row in order), reverse=True)
        for row in order:
            assert 1 <= row["roll"] <= 20 and row["total"] == row["roll"] + row["bonus"]
            assert set(row) >= {"name", "roll", "bonus", "total", "npc"}
        assert next(row for row in order if row["name"] == "Arin")["bonus"] == 5
        assert next(row for row in order if row["name"] == "Chef Gobelin")["npc"] is True
        # Everybody sees it, even the owner who is not at the table.
        assert (await table.read("owner"))[-1]["id"] == message["id"]
        assert (await table.read("Alice"))[-1]["id"] == message["id"]


async def test_roll_alias_bounds_and_errors(app, client):
    async with Table(app, client) as table:
        rolled = await table.say("Alice", "/roll 2d6+3")
        assert rolled["kind"] == "roll" and len(rolled["data"]["dice"]) == 2
        assert rolled["data"]["total"] == sum(rolled["data"]["dice"]) + 3
        assert (await table.read("Carole"))[-1]["id"] == rolled["id"]
        assert (await table.say("Alice", "/r d20"))["kind"] == "roll"
        for body in ("/roll 1000d6", "/roll 2d100000", "/roll bonjour", "/roll 2d6+99999"):
            refused = await table.say("Alice", body)
            assert refused["kind"] == "system" and refused["sender_person_id"] is None
            assert refused["recipients"] == [{"person_id": table.ids["Alice"], "name": "Alice"}]
            assert refused["id"] not in {row["id"] for row in await table.read("Carole")}


def test_roll_dice_grammar():
    assert roll_dice("")["dice"] and len(roll_dice("")["dice"]) == 1
    result = roll_dice("2d6 + 1d4 - 1")
    assert len(result["dice"]) == 3 and result["modifier"] == -1
    assert result["total"] == sum(result["dice"]) - 1
    assert roll_dice("-1d4+5")["total"] in {1, 2, 3, 4}
    for bad in ("0d6", "2d1", "d", "2d6 3", "5", "2d6+" + "9" * 50):
        with pytest.raises(CommandError):
            roll_dice(bad)


async def test_me_who_help_and_unknown(app, client):
    async with Table(app, client) as table:
        acted = await table.say("Alice", "/me sourit")
        assert (acted["kind"], acted["body"], acted["sender_name"]) == ("me", "sourit", "Alice")
        assert (await table.read("Carole"))[-1]["id"] == acted["id"]
        for body, expected in (("/qui", "Jean Pierre"), ("/aide", "/roll"), ("/nimporte", "inconnue"), ("/me", "action")):
            reply = await table.say("Alice", body)
            assert reply["kind"] == "system" and expected in reply["body"]
            assert reply["id"] not in {row["id"] for row in await table.read("Carole")}


async def test_npc_command_needs_gm_or_manager_and_stays_private(app, client):
    async with Table(app, client) as table:
        refused = await table.say("Alice", "/pnj Gobelin +2")
        assert refused["kind"] == "system" and "MJ" in refused["body"]
        added = await table.say("Carole", "/pnj Chef Gobelin +2")
        assert added["id"] not in {row["id"] for row in await table.read("Alice")}
        gm = lambda rows: next(row for row in rows if row["player"] == "Carole")  # noqa: E731
        sheet = gm((await table.phones["Carole"].get(table.base + "/roster")).json()["members"])
        assert [(npc["name"], npc["initiative_bonus"]) for npc in sheet["npcs"]] == [("Chef Gobelin", 2)]
        await table.say("Carole", "/pnj Chef Gobelin -1")  # same name: updated, not doubled
        await table.say("Carole", "/pnj Rat")
        sheet = gm((await table.phones["Carole"].get(table.base + "/roster")).json()["members"])
        assert [(npc["name"], npc["initiative_bonus"]) for npc in sheet["npcs"]] == [("Chef Gobelin", -1), ("Rat", 0)]
        await table.say("Carole", "/pnj -Chef Gobelin")
        sheet = gm((await table.phones["Carole"].get(table.base + "/roster")).json()["members"])
        assert [npc["name"] for npc in sheet["npcs"]] == ["Rat"]
        assert "Aucun PNJ" in (await table.say("Carole", "/pnj -Rien"))["body"]
        # A manager without a seat keeps NPCs on their own sheet.
        await table.say("owner", "/pnj Ombre +1")
        owner = next(row for row in (await client.get(table.base + "/roster")).json()["members"]
                     if row["player"] == "MJ")
        assert [npc["name"] for npc in owner["npcs"]] == ["Ombre"]
        assert "Ombre" in {row["name"] for row in (await table.say("Alice", "/init"))["data"]["order"]}


async def run_agents(app):
    while identifier := await claim_job(app):
        await process_job(app, identifier)


async def test_rule_question_answer_reaches_everybody_with_asker_and_citations(app, client):
    async with Table(app, client) as table:
        question = await table.say("Alice", "/regle Comment fonctionne la concentration ?")
        assert question["kind"] == "rule_question" and question["sender_name"] == "Alice"
        await run_agents(app)
        answers = [row for row in await table.read("Jean Pierre") if row["kind"] == "rule_answer"]
        assert answers and answers[0]["sender_person_id"] is None
        assert answers[0]["data"]["asker"] == "Alice (Arin)"
        assert answers[0]["data"]["citations"] and all(row["title"] for row in answers[0]["data"]["citations"])
        assert (await table.say("Alice", "/r? Et la vision dans le noir ?"))["kind"] == "rule_question"
        assert "Posez" in (await table.say("Alice", "/regle"))["body"]


async def test_rule_command_respects_the_knowledge_plugin(app, client):
    async with Table(app, client) as table:
        version = (await client.get(table.base)).json()["version"]
        await client.patch(table.base + "/plugins", json={"expected_version": version, "enabled": {"knowledge": False}})
        refused = await table.say("Alice", "/regle Une question ?")
        assert refused["kind"] == "system" and "Activez" in refused["body"]
        assert [row["id"] for row in await table.read("Alice")] == [refused["id"]]
        assert (await table.say("Alice", "/roll d6"))["kind"] == "roll"  # the chat itself goes on


async def test_voice_question_posts_the_transcript_and_private_stays_out(app, client):
    pcm = b"\1\0" * 16000
    async with Table(app, client) as table:
        alice = table.phones["Alice"]
        spoken = await alice.post(table.base + "/knowledge/voice-question", content=pcm)
        assert spoken.status_code == 202, spoken.text
        rows = await table.read("Carole")
        assert [(row["kind"], row["body"]) for row in rows] == [("rule_question", app.state.gpu.transcript)]
        await run_agents(app)
        assert any(row["kind"] == "rule_answer" for row in await table.read("Carole"))
        before = len(await table.read("Carole"))
        private = await alice.post(table.base + "/knowledge/voice-question?private=true", content=pcm)
        assert private.status_code == 202, private.text
        await run_agents(app)
        assert len(await table.read("Carole")) == before


async def test_voice_command_launches_the_initiative_instead_of_asking_the_agent(app, client):
    pcm = b"\1\0" * 16000
    async with Table(app, client) as table:
        app.state.gpu.transcript = "Lance l'initiative !"
        spoken = await table.phones["Alice"].post(table.base + "/knowledge/voice-question", content=pcm)
        assert spoken.status_code == 202, spoken.text
        assert spoken.json()["command"] == "/init" and spoken.json()["items"] == []
        assert (await table.read("Carole"))[-1]["kind"] == "init"
        async with app.state.db.sessions() as db:
            assert not (await db.scalars(select(m.KnowledgeJob))).all()
        # A rules question merely mentioning it is still a rules question.
        app.state.gpu.transcript = "Comment se calcule l'initiative ?"
        spoken = await table.phones["Alice"].post(table.base + "/knowledge/voice-question", content=pcm)
        assert spoken.json()["items"]


@pytest.mark.parametrize("without_base", [False, True])
async def test_rule_questions_work_in_a_fresh_table_link_lobby(app, client, without_base):
    """A lobby made only of a title and a table link, before any game start, on both paths."""
    _, session_id = await lobby(client)
    base = f"/api/v1/sessions/{session_id}"
    state = (await client.get(base)).json()
    assert state["knowledge_base_id"] == "dnd5e-srd-2024" and state["status"] == "DRAFT"
    plugins = {row["id"]: row["enabled"] for row in (await client.get(base + "/plugins")).json()["items"]}
    assert plugins["knowledge"] and plugins["system.dnd5e"]
    if without_base:
        async with app.state.db.sessions() as db:
            session = await db.get(m.Session, session_id)
            session.knowledge_base_id = session.knowledge_revision = None
            await db.commit()
    token = (await client.post(base + "/seat-link")).json()["url"].split("#", 1)[1]
    player = phone(app)
    try:
        assert (await player.post("/api/v1/seat-invite/claim", json={
            "token": token, "player": "Alice", "consents": CONSENTS})).status_code == 200
        typed = await player.post(base + "/chat", json={"client_id": str(uuid4()),
                                                        "body": "/regle Comment fonctionne la concentration ?"})
        assert typed.json()["messages"][0]["kind"] == "rule_question", typed.text
        spoken = await player.post(base + "/knowledge/voice-question", content=b"\1\0" * 16000)
        assert spoken.status_code == 202, spoken.text
        await run_agents(app)
        rows = (await client.get(base + "/chat")).json()["messages"]
        assert sorted(row["kind"] for row in rows if row["kind"].startswith("rule_")).count("rule_question") == 2
        answers = [row for row in rows if row["kind"] == "rule_answer"]
        assert len(answers) >= 2 and all(row["body"] for row in answers)
        assert all(row["data"]["asker"] == "Alice" and row["data"]["citations"] for row in answers)
        assert (await client.get(base)).json()["knowledge_base_id"] == "dnd5e-srd-2024"
    finally:
        await player.aclose()


async def test_chat_is_closed_once_the_game_ended(app, client):
    _, session = await lobby(client)
    await prepare(client, session)
    base = f"/api/v1/sessions/{session}"
    assert (await client.post(base + "/start")).status_code == 200
    said = await client.post(base + "/chat", json={"client_id": str(uuid4()), "body": "avant la fin"})
    assert said.status_code == 200, said.text
    assert (await client.post(base + "/stop")).status_code == 200
    late = await client.post(base + "/chat", json={"client_id": str(uuid4()), "body": "après"})
    assert late.status_code == 409
    assert [row["body"] for row in (await client.get(base + "/chat")).json()["messages"]] == ["avant la fin"]


async def test_chat_needs_access_to_the_lobby(app, client):
    async with Table(app, client) as table:
        stranger = phone(app)
        try:
            assert (await stranger.get(table.base + "/chat")).status_code == 401
            assert (await stranger.post(table.base + "/chat", json={"client_id": str(uuid4()), "body": "x"})).status_code == 401
        finally:
            await stranger.aclose()


async def test_personal_export_and_erasure_follow_the_private_messages(app, client):
    async with Table(app, client) as table:
        await table.say("Alice", "SAID-BY-ALICE")
        await table.say("Alice", "@Carole WHISPER-TO-CAROLE")
        await table.say("Carole", "@Alice WHISPER-TO-ALICE")
        await table.say("Carole", "@Alice @Jean Pierre WHISPER-TO-BOTH")
        await table.say("Carole", "SAID-BY-CAROLE")
        order = (await table.say("Carole", "/init"))["data"]["order"]
        assert any(row.get("person_id") == table.ids["Alice"] for row in order)
        await table.say("Alice", "/regle Comment fonctionne la concentration ?")
        await run_agents(app)

        exported = await table.phones["Alice"].get("/api/v1/me/export")
        assert exported.status_code == 200
        chat = {row["body"] for row in exported.json()["chat_messages"]}
        assert {"SAID-BY-ALICE", "WHISPER-TO-CAROLE", "WHISPER-TO-ALICE", "WHISPER-TO-BOTH"} <= chat
        assert "SAID-BY-CAROLE" not in chat  # table talk of others is not this person's data
        assert "WHISPER-TO-ALICE" not in (await table.phones["Jean Pierre"].get("/api/v1/me/export")).text

        erased = await table.phones["Alice"].request("DELETE", "/api/v1/me", json={"confirmation": "SUPPRIMER"})
        assert erased.status_code == 204, erased.text
        carole = await table.read("Carole")
        text = json.dumps(carole, ensure_ascii=False)
        for gone in ("SAID-BY-ALICE", "WHISPER-TO-CAROLE", "WHISPER-TO-ALICE", "concentration", "Arin", table.ids["Alice"]):
            assert gone not in text
        # A whisper to two people survives without the erased one.
        both = next(row for row in carole if row["body"] == "WHISPER-TO-BOTH")
        assert [row["name"] for row in both["recipients"]] == ["Jean Pierre"]
        assert "SAID-BY-CAROLE" in text
        roster = (await client.get(table.base + "/roster")).json()["members"]
        assert "Alice" not in {row["player"] for row in roster}
        settings = await session_settings(app, table.session)
        assert table.ids["Alice"] not in json.dumps(settings) and "Arin" not in json.dumps(settings)


async def session_settings(app, session_id):
    async with app.state.db.sessions() as db:
        return (await db.get(m.Session, session_id)).settings_json


async def test_deleting_the_game_deletes_its_chat(app, client):
    async with Table(app, client) as table:
        await table.say("Alice", "@Carole secret")
        assert (await client.delete(table.base)).status_code == 204
        async with app.state.db.sessions() as db:
            assert not (await db.scalars(select(m.ChatMessage))).all()
            assert not (await db.scalars(select(m.ChatRecipient))).all()
