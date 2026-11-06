"""Secret group saves, dice and turns by voice, and questions about the recent transcript."""
import json
import logging
from types import SimpleNamespace
from uuid import uuid4

import pytest
from dungeonbot import cloud_agents
from dungeonbot import models as m
from dungeonbot.knowledge import LINE_MAX_CHARS, LINES_MAX_CHARS
from dungeonbot.wake import (
    WINDOW_DEFAULT,
    WINDOW_MAX,
    WakeCall,
    parse_follow_up,
    parse_wake,
    spoken_dice,
    unparsed_roll,
)
from dungeonbot_contracts.llm import ChatResult
from sqlalchemy import select
from test_lobby_chat import Table, phone, run_agents
from test_wake import PCM, Live

SAVE_FIELDS = {"name", "person_id", "roll", "bonus", "total", "passed", "missing_bonus"}


async def seat_of(table, player):
    rows = (await table.client.get(table.base + "/roster")).json()["members"]
    return next(row for row in rows if row["player"] == player)


# ------------------------------------------------------------------------------------- secret saves


async def test_save_rolls_every_seated_player_with_their_bonus(app, client):
    async with Table(app, client) as table:
        alice = await seat_of(table, "Alice")
        await table.phones["Alice"].patch(table.base + f"/roster/{alice['seat_id']}", json={"saves": {"dex": 5}})
        rolled = await table.say("Carole", "/save dex 14")
        assert rolled["kind"] == "save" and rolled["data"]["dc"] == 14 and rolled["data"]["label"] == "DEX"
        rows = {row["name"]: row for row in rolled["data"]["rows"]}
        assert set(rows) == {"Arin", "Le Grand Sage"}  # the GM and the free seat do not roll
        assert all(set(row) == SAVE_FIELDS for row in rows.values())
        arin, sage = rows["Arin"], rows["Le Grand Sage"]
        assert (arin["bonus"], arin["missing_bonus"]) == (5, False)
        assert (sage["bonus"], sage["missing_bonus"]) == (0, True)
        for row in rows.values():
            assert 1 <= row["roll"] <= 20 and row["total"] == row["roll"] + row["bonus"]
            assert row["passed"] is (row["total"] >= 14)


@pytest.mark.parametrize("line, ability, dc", [("/save dex", "dex", None), ("/save DEX 14", "dex", 14), ("/save for 12", "str", 12),
                                               ("/save str 12", "str", 12), ("/save sag", "wis", None), ("/save wis 9", "wis", 9),
                                               ("/save con", "con", None), ("/save int", "int", None), ("/save cha 1", "cha", 1)])
async def test_save_accepts_each_ability_with_an_optional_dc(app, client, line, ability, dc):
    async with Table(app, client) as table:
        rolled = await table.say("owner", line)
        assert (rolled["kind"], rolled["data"]["ability"], rolled["data"]["dc"]) == ("save", ability, dc)
        if dc is None:
            assert all(row["passed"] is None for row in rolled["data"]["rows"])


@pytest.mark.parametrize("line", ["/save", "/save luck", "/save dex abc", "/save dex 14 15", "/save dex 0", "/save dex 100"])
async def test_save_explains_a_bad_line_to_the_sender_only(app, client, line):
    async with Table(app, client) as table:
        reply = await table.say("Carole", line)
        assert reply["kind"] == "system" and await table.read("Alice") == []


async def test_save_is_refused_discreetly_to_a_player(app, client):
    async with Table(app, client) as table:
        refused = await table.say("Alice", "/save dex 14")
        assert refused["kind"] == "system" and "MJ" in refused["body"]
        assert await table.read("Carole") == [] and await table.read("Jean Pierre") == []


async def test_a_secret_save_reaches_the_gm_and_the_managers_only(app, client):
    async with Table(app, client) as table:
        before = (await table.phones["Alice"].get(table.base + "/chat")).json()["cursor"]
        rolled = await table.say("Carole", "/save dex 14")
        assert [row["id"] for row in await table.read("Carole")] == [rolled["id"]]
        assert [row["id"] for row in await table.read("owner")] == [rolled["id"]]
        for player in ("Alice", "Jean Pierre"):
            browser = table.phones[player]
            assert await table.read(player) == []
            assert (await browser.get(table.base + f"/chat?after={before}")).json()["messages"] == []
            ledger = (await browser.get(table.base + "/events?after_seq=0")).text
            assert "Jet secret" not in ledger and "missing_bonus" not in ledger and '"rows"' not in ledger
            events = [row for row in json.loads(ledger) if row["event_type"] == "chat.message"]
            assert [{key: value for key, value in row["payload"].items() if value is not None}
                    for row in events] == [{"message_id": rolled["id"]}]
            exported = (await browser.get("/api/v1/me/export")).text
            assert "Jet secret" not in exported and "missing_bonus" not in exported
        for browser in (table.phones["Carole"], client):  # nor in anyone's export, the rows being everybody's
            assert "missing_bonus" not in (await browser.get("/api/v1/me/export")).text


async def test_a_player_holding_the_gm_seat_on_a_shared_phone_stays_out(app, client):
    async with Table(app, client) as table:
        rolled = await table.say("Carole", "/save dex 14")
        async with app.state.db.sessions() as db:
            session = await db.get(m.Session, table.session)
            seats = [{**seat, "phone_holder": table.ids["Alice"]} if seat.get("role") == "gm" else seat
                     for seat in session.settings_json["table_seats"]]
            session.settings_json = {**session.settings_json, "table_seats": seats}
            await db.commit()
        assert rolled["id"] not in {row["id"] for row in await table.read("Alice")}
        reply = await table.phones["Alice"].post(table.base + f"/chat?as_person={table.ids['Carole']}", json={
            "client_id": str(uuid4()), "body": "/save dex"})
        assert reply.status_code == 200 and reply.json()["messages"][0]["kind"] == "system"


async def test_a_gm_seat_that_changes_loses_the_old_saves(app, client):
    async with Table(app, client) as table:
        await table.say("Carole", "/save dex")
        seat = await seat_of(table, "Carole")
        assert (await client.patch(table.base + f"/roster/{seat['seat_id']}", json={"role": "player"})).status_code == 200
        assert await table.read("Carole") == []


async def test_a_save_is_never_spoken(app, client):
    async with Live(app, client) as table:
        await table.hear("/save dex 14", "Carole")
        await table.hear("Merlin, /save dex 14", "Carole")
        await table.hear("Merlin, save dex 14", "Carole")
        assert not [row for row in await table.read("Carole") if row["kind"] == "save"]


async def test_erasing_a_player_takes_their_row_out_of_a_save(app, client):
    async with Table(app, client) as table:
        await table.say("Carole", "/save dex 14")
        erased = await table.phones["Alice"].request("DELETE", "/api/v1/me", json={"confirmation": "SUPPRIMER"})
        assert erased.status_code == 204, erased.text
        kept = (await table.read("Carole"))[-1]
        assert [row["name"] for row in kept["data"]["rows"]] == ["Le Grand Sage"] and "Arin" not in kept["body"]


async def test_help_shows_save_to_the_gm_and_the_managers_only(app, client):
    async with Table(app, client) as table:
        assert "/save" not in (await table.say("Alice", "/help"))["body"]
        assert "/save dex 14" in (await table.say("Carole", "/help"))["body"]
        assert "/save dex 14" in (await table.say("owner", "/help"))["body"]


# ------------------------------------------------------------------------------------------- dice


@pytest.mark.parametrize("line, formula", [
    ("deux d6 plus trois", "2d6+3"), ("2d6+3", "2d6+3"), ("2D6+3", "2d6+3"), ("2d6 + 3", "2d6+3"), ("2 d 6 + 3", "2d6+3"),
    ("deux D6 +3", "2d6+3"), ("deux dés de 6 plus trois", "2d6+3"), ("deux dés de six moins un", "2d6-1"),
    ("2 dés 6", "2d6"), ("deux de 6", "2d6"), ("un dé de vingt", "1d20"), ("une d4", "1d4"), ("un d20.", "1d20"),
    ("d20", "1d20"), ("dé 6", "1d6"), ("de 6", "1d6"), ("dés de 6", "1d6"), ("un dé cent", "1d100"), ("dix d10", "10d10"),
    ("trois d8 moins deux", "3d8-2"), ("d12 plus dix-sept", "1d12+17"), ("2d6−1", "2d6-1"), ("un dé à vingt faces", "1d20"),
    ("deux dés de six faces plus un", "2d6+1"), ("2d6+1d4+3", "2d6+1d4+3"),
])
def test_spoken_formulas(line, formula):
    assert spoken_dice(line) in ({formula, "d20"} if line == "d20" else {formula})


@pytest.mark.parametrize("line", ["", "dix", "deux", "6", "2 + 3", "un sort", "une boule de feu", "deux machins", "2d", "d",
                                  "deux dés", "deux d6 plus", "deux d6 de dégâts", "deux d6 plus trois sur la table"])
def test_not_a_formula(line):
    assert spoken_dice(line) is None


@pytest.mark.parametrize("line", ["Merlin, lance deux d6 plus trois", "Merlin lance deux d6 plus trois", "Merlin lance 2d6+3.",
                                  "Hé Merlin, jette 2d6+3", "Merlin, on lance 2d6+3", "Merlin, lancez 2d6+3 !"])
def test_a_roll_is_an_address(line):
    assert parse_wake(line) == WakeCall("roll", "2d6+3")


@pytest.mark.parametrize("line", ["Merlin, lance une boule de feu", "Merlin lance un sort", "Merlin, lance une boule de feu ?",
                                  "Merlin, lance deux machins ?", "Merlin, jette ton épée ?", "Merlin, lance les dés ?",
                                  "lance deux d6", "le mage Merlin lance deux d6"])
def test_a_roll_not_understood_is_no_rule_question(line):
    assert parse_wake(line) is None


def test_a_roll_does_not_collide_with_the_initiative():
    for line in ("Merlin, lance l'init", "Merlin, lance l'initiative", "Merlin, on lance l'init", "Merlin, jette l'initiative"):
        assert parse_wake(line).kind == "init"
    assert not unparsed_roll("Merlin, lance l'init") and unparsed_roll("Merlin, lance deux machins")
    assert parse_wake("Merlin, lancer une boule de feu ça coûte quoi ?").kind == "rule"  # a question, not an order


async def test_written_roll_shows_what_was_understood(app, client):
    async with Table(app, client) as table:
        rolled = await table.say("Alice", "Merlin, lance 2d6+3")
        assert (rolled["kind"], rolled["sender_name"]) == ("roll", "Alice")
        assert rolled["body"] == f"2d6+3 → {rolled['data']['total']}"
        assert 5 <= rolled["data"]["total"] <= 15 and len(rolled["data"]["dice"]) == 2
        assert rolled["id"] in {row["id"] for row in await table.read("Jean Pierre")}
        beyond = await table.say("Alice", "Merlin, lance 1000d6")
        assert beyond["kind"] == "system" and "limités" in beyond["body"]
        said = await table.say("Alice", "Merlin lance un sort")
        assert (said["kind"], said["body"]) == ("say", "Merlin lance un sort")


async def test_spoken_roll_is_public_under_the_speaker(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin, lance deux d6 plus trois", "Alice")
        rows = await table.read("Carole")
        assert [(row["kind"], row["sender_name"]) for row in rows] == [("roll", "Alice")]
        assert rows[0]["body"] == f"2d6+3 → {rows[0]['data']['total']}"
        assert await table.jobs() == []


async def test_spoken_roll_of_an_unknown_voice_gets_a_neutral_name(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin, lance un d20")
        rows = await table.read("Carole")
        assert [(row["kind"], row["sender_name"], row["sender_person_id"]) for row in rows] == [("roll", "Quelqu'un", None)]


@pytest.mark.parametrize("line", ["Merlin, lance une boule de feu ?", "Merlin, lance deux machins", "Merlin lance 1000d6",
                                  "Merlin, lance 2d100000", "Merlin, lance 0d6"])
async def test_a_spoken_roll_that_fails_does_nothing(app, client, line):
    async with Live(app, client) as table:
        await table.client.put(table.base + "/knowledge/auto", json={"enabled": True})
        await table.hear(line, "Alice")
        for who in ("Alice", "Carole"):
            assert await table.read(who) == []
        assert await table.jobs() == []


async def test_a_split_roll_and_a_revision_roll_once(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin", "Alice")
        utterance = await table.hear("Lance deux d6", "Alice", gap=1000)
        await table.deliver("utterance.classification", utterance, revision=2, text="x", start_ms=table.clock - 1000,
                            end_ms=table.clock, person_id=table.ids["Alice"],
                            metadata={"pipeline": "table", "attribution": "presence"},
                            interpretation={"clean_text": "Lance deux d6.", "category": "RULES_MECHANICS"})
        assert [row["kind"] for row in await table.read("Carole")] == ["roll"]


async def test_push_to_talk_rolls_too_and_a_failed_roll_asks_nothing(app, client):
    async with Table(app, client) as table:
        app.state.gpu.transcript = "Lance deux d6 plus trois"
        spoken = await table.phones["Alice"].post(table.base + "/knowledge/voice-question", content=PCM)
        assert spoken.json()["command"] == "/roll"
        app.state.gpu.transcript = "Lance une boule de feu"
        spoken = await table.phones["Alice"].post(table.base + "/knowledge/voice-question", content=PCM)
        assert spoken.status_code == 202 and spoken.json()["items"] == []
        assert [row["kind"] for row in await table.read("Carole")] == ["roll"]


# ------------------------------------------------------------------------------------------ turns


@pytest.mark.parametrize("line", ["Merlin, tour suivant", "Merlin tour suivant", "Merlin, suivant !", "Merlin, au suivant",
                                  "Merlin, prochain tour", "Merlin, joueur suivant."])
def test_next_turn_orders(line):
    assert parse_wake(line).kind == "next"


@pytest.mark.parametrize("line", ["Merlin, à qui le tour", "Merlin, à qui le tour ?", "Merlin à qui le tour", "Merlin, c'est à qui ?",
                                  "Merlin, c'est à qui de jouer ?", "Merlin, à qui de jouer", "Merlin, c’est le tour de qui ?",
                                  "Merlin, qui joue ?"])
def test_whose_turn_orders(line):
    assert parse_wake(line).kind == "turn"


@pytest.mark.parametrize("line", ["Merlin suivant le chemin", "Merlin a qui il veut", "Merlin qui joue aux échecs"])
def test_a_turn_order_is_a_whole_sentence(line):
    assert parse_wake(line) is None


async def order_of(table):
    async with table.app.state.db.sessions() as db:
        session = await db.get(m.Session, table.session)
        return session.settings_json["turns"]


async def test_init_stores_the_order_and_next_goes_round(app, client):
    async with Table(app, client) as table:
        await table.say("Carole", "/npc Gobelin +2")
        rolled = await table.say("Alice", "/init")
        names = [row["name"] for row in rolled["data"]["order"]]
        turns = await order_of(table)
        assert [row["name"] for row in turns["order"]] == names and "Gobelin" in names
        assert (turns["index"], turns["round"]) == (0, 1)
        shown = await table.say("Alice", "/turn")
        assert shown["kind"] == "system" and shown["body"] == f"Tour 1 : {names[0]}"
        assert shown["id"] not in {row["id"] for row in await table.read("Carole")}
        for name in names[1:]:
            line = await table.say("Carole", "/next")
            assert (line["kind"], line["body"]) == ("system", f"Tour 1 : {name}")
            assert line["id"] in {row["id"] for row in await table.read("Jean Pierre")}
        assert (await table.say("owner", "/next"))["body"] == f"Tour 2 : {names[0]}"
        assert (await order_of(table))["round"] == 2
        await table.say("Alice", "/init")  # a new initiative starts over
        assert ((await order_of(table))["index"], (await order_of(table))["round"]) == (0, 1)


async def test_next_is_for_the_gm_and_the_managers(app, client):
    async with Table(app, client) as table:
        await table.say("Alice", "/init")
        refused = await table.say("Alice", "/next")
        assert refused["kind"] == "system" and "MJ" in refused["body"]
        assert refused["id"] not in {row["id"] for row in await table.read("Carole")}
        assert (await order_of(table))["index"] == 0


async def test_turn_commands_without_an_initiative_give_a_hint(app, client):
    async with Table(app, client) as table:
        for who, line in (("Carole", "/next"), ("Alice", "/turn"), ("owner", "/next")):
            reply = await table.say(who, line)
            assert reply["kind"] == "system" and "/init" in reply["body"]
        assert await table.read("Jean Pierre") == []


async def test_turns_stay_out_of_the_shared_settings(app, client):
    async with Table(app, client) as table:
        await table.say("Alice", "/init")
        assert "turns" not in (await table.phones["Alice"].get(table.base)).json()["settings"]


async def test_spoken_turns(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin, à qui le tour ?", "Alice")
        hint = await table.read("Alice")
        assert [row["kind"] for row in hint] == ["system"] and await table.read("Carole") == []
        await table.hear("Merlin, lance l'init", "Carole")
        names = [row["name"] for row in (await table.read("Carole"))[-1]["data"]["order"]]
        await table.hear("Merlin, à qui le tour", "Alice")  # anyone, for everyone: the table heard the question
        assert (await table.read("Carole"))[-1]["body"] == f"Tour 1 : {names[0]}"
        await table.hear("Merlin, tour suivant", "Alice")
        assert (await order_of(table))["index"] == 0  # refused
        assert "MJ" in (await table.read("Alice"))[-1]["body"]
        await table.hear("Merlin, tour suivant", "Carole")
        assert (await table.read("Alice"))[-1]["body"] == f"Tour 1 : {names[1]}"
        await table.hear("Merlin, tour suivant")  # an unknown voice is refused without a word
        assert (await order_of(table))["index"] == 1
        await table.hear("Merlin, à qui le tour ?")
        assert (await table.read("Jean Pierre"))[-1]["body"] == f"Tour 1 : {names[1]}"


async def test_written_turn_orders(app, client):
    async with Table(app, client) as table:
        await table.say("Alice", "/init")
        assert (await table.say("Alice", "Merlin, à qui le tour ?"))["kind"] == "system"
        assert "Tour 1" in (await table.say("Carole", "Merlin, tour suivant"))["body"]


async def test_erasing_someone_leaves_the_turn_on_whoever_holds_it(app, client):
    async with Table(app, client) as table:
        order = (await table.say("Carole", "/init"))["data"]["order"]
        names = [row["name"] for row in order]
        last = names[-1]
        for _ in names[:-1]:
            await table.say("Carole", "/next")
        victim = next(name for name in ("Alice", "Jean Pierre") if names.index(
            {"Alice": "Arin", "Jean Pierre": "Le Grand Sage"}[name]) != len(names) - 1)
        erased = await table.phones[victim].request("DELETE", "/api/v1/me", json={"confirmation": "SUPPRIMER"})
        assert erased.status_code == 204, erased.text
        assert (await table.say("Carole", "/turn"))["body"] == f"Tour 1 : {last}"


# ------------------------------------------------------------------------- questions on the transcript


class FakeModel:
    """Stands for the provider: no network, and it keeps what it was sent."""
    enabled = True
    config = SimpleNamespace(provider="anthropic")

    def __init__(self, answer="Alice a joué en dernier."):
        self.calls, self.answer = [], answer

    def model(self, tier):
        return "fake-" + tier

    async def chat(self, *, system, messages, tier="fast", max_tokens=1024, tools=None, timeout=None, **_):
        self.calls.append({"system": system, "user": json.loads(messages[0]["content"]), "tier": tier,
                           "max_tokens": max_tokens})
        return ChatResult(text=json.dumps({"answer": self.answer}), model="fake-" + tier)


@pytest.fixture
def model(monkeypatch):
    fake = FakeModel()
    monkeypatch.setattr(cloud_agents, "client", lambda: fake)
    return fake


async def open_to_provider(table, opt_in=True, people=("Alice", "Jean Pierre", "Carole")):
    """Paper consent grants everybody: the people left out withdraw."""
    async with table.app.state.db.sessions() as db:
        session = await db.get(m.Session, table.session)
        session.settings_json = {**session.settings_json, "remote_llm_opt_in": opt_in}
        await db.commit()
    for who in {"Alice", "Jean Pierre", "Carole"} - set(people):
        await table.phones[who].post("/api/v1/consents", json={"scope": "remote_llm", "granted": False})


@pytest.mark.parametrize("line, count, question", [
    ("Merlin, regarde les 5 derniers dialogues et dis-moi qui a joué en dernier", 5, "dis-moi qui a joué en dernier"),
    ("Merlin regarde les 5 derniers dialogues et dis-moi qui a joué", 5, "dis-moi qui a joué"),
    ("Merlin, regarde les cinq dernières répliques, qui a parlé ?", 5, "qui a parlé ?"),
    ("Merlin, regarde les vingt derniers échanges puis résume", 20, "résume"),
    ("Merlin, regarde les derniers échanges et dis-moi qui a parlé", WINDOW_DEFAULT, "dis-moi qui a parlé"),
    ("Merlin, regarde les 500 derniers dialogues et résume", WINDOW_MAX, "résume"),
    ("Merlin, regarde les 0 derniers dialogues et résume", 1, "résume"),
    ("Merlin, regarde la dernière réplique et dis-moi qui parle", 1, "dis-moi qui parle"),
    ("Merlin, regarde qui a joué en dernier", WINDOW_DEFAULT, "qui a joué en dernier"),
    ("Merlin, regarde et dis-moi qui a joué", WINDOW_DEFAULT, "dis-moi qui a joué"),
    ("Merlin, regarde : la porte est fermée ?", WINDOW_DEFAULT, "la porte est fermée ?"),
])
def test_regarde_with_and_without_a_count(line, count, question):
    assert parse_wake(line) == WakeCall("ask", question, count)


@pytest.mark.parametrize("line", ["Merlin regarde la porte", "Merlin, regarde la porte.", "Merlin regarde qui arrive",
                                  "Merlin regarde par la fenêtre ?", "Merlin, regarde les 5 derniers dialogues",
                                  "Je regarde les 5 derniers dialogues et dis-moi qui a joué",
                                  "Hier Merlin, regarde les 5 derniers dialogues et résume",
                                  "regarde les 5 derniers dialogues et dis-moi qui a joué",
                                  "Merlin, tu regardes les 5 derniers dialogues", "Merlin, regarde-moi ça"])
def test_regarde_does_not_fire_otherwise(line):
    assert parse_wake(line) is None or parse_wake(line).kind != "ask"


def test_regarde_after_a_lone_name():
    assert parse_follow_up("Regarde qui a joué en dernier").kind == "ask"
    assert parse_follow_up("Regarde les 3 derniers échanges et résume") == WakeCall("ask", "résume", 3)
    assert parse_follow_up("Regarde la porte.") is None


async def test_context_is_the_last_lines_oldest_first_with_the_corrected_text(app, client, model):
    async with Live(app, client) as table:
        await open_to_provider(table)
        await table.hear("Trop ancien pour la fenêtre.", "Alice")
        first = await table.hear("je tente la port", "Alice")
        await table.deliver("utterance.classification", first, revision=2, text="x", start_ms=table.clock - 1000,
                            end_ms=table.clock, person_id=table.ids["Alice"],
                            metadata={"pipeline": "table", "attribution": "presence"},
                            interpretation={"clean_text": "Je tente la porte.", "category": "IN_CHARACTER"})
        await table.hear("Je passe mon tour.", "Jean Pierre")
        await table.hear("Merlin, regarde les 2 derniers dialogues et dis-moi qui a joué en dernier", "Carole")
        await run_agents(app)
        assert [call["user"] for call in model.calls] == [{
            "question": "dis-moi qui a joué en dernier",
            "repliques": ["Alice (Arin) : Je tente la porte.", "Jean Pierre (Le Grand Sage) : Je passe mon tour."]}]
        system = model.calls[0]["system"]
        assert "UNIQUEMENT d'après ces répliques" in system and "tu ne sais pas" in system and "N'invente rien" in system
        assert model.calls[0]["max_tokens"] <= 400
        rows = await table.read("Alice")
        assert [row["kind"] for row in rows] == ["rule_question", "rule_answer"]
        assert rows[0]["sender_name"] == "Carole"
        answer = rows[1]
        assert answer["body"] == "Alice a joué en dernier." and answer["data"]["context_lines"] == 2
        assert answer["data"]["asker"] == "Carole"


async def test_the_default_window_and_the_bound(app, client, model):
    async with Live(app, client) as table:
        await open_to_provider(table)
        for index in range(WINDOW_MAX + 3):
            await table.hear(f"Réplique {index}.", "Alice", gap=10)
        await table.hear("Merlin, regarde qui a parlé ?", "Carole")
        await table.say("Carole", "/ask 500 qui a parlé ?")
        await run_agents(app)
        default, widest = (call["user"]["repliques"] for call in model.calls)
        assert len(default) == WINDOW_DEFAULT and default[-1].endswith(f"Réplique {WINDOW_MAX + 2}.")
        # The spoken question above is a line of the transcript by then.
        assert len(widest) == WINDOW_MAX and widest[0].endswith("Réplique 4.")


async def test_the_input_is_bounded(app, client, model):
    async with Live(app, client) as table:
        await open_to_provider(table)
        for _ in range(30):
            await table.hear("x" * 2000, "Alice", gap=10)
        await table.say("Carole", "/ask 30 qui a parlé ?")
        await run_agents(app)
        lines = model.calls[0]["user"]["repliques"]
        assert all(len(line) <= LINE_MAX_CHARS + 40 for line in lines) and sum(map(len, lines)) <= LINES_MAX_CHARS
        assert (await table.read("Carole"))[-1]["data"]["context_lines"] == len(lines) < 30


async def test_context_leaves_out_what_must_not_be_read(app, client, model):
    async with Live(app, client) as table:
        await open_to_provider(table)
        await table.hear("LIGNE-GARDEE.", "Alice")
        await table.say("Alice", "@Carole CHUCHOTEMENT")
        kept = await table.hear("Il pleut.", "Alice")
        gone = await table.hear("LIGNE-REMPLACEE.", "Alice")
        await table.deliver("utterance.superseded", gone, revision=2, metadata={"superseded_by": kept}, start_ms=1, end_ms=2)
        noise = await table.hear("LIGNE-ECARTEE.", "Alice")
        await table.deliver("utterance.classification", noise, revision=2, text="x", start_ms=table.clock - 1000,
                            end_ms=table.clock, person_id=table.ids["Alice"],
                            metadata={"pipeline": "table", "attribution": "presence", "curation": {"discard": True}},
                            interpretation={"clean_text": "LIGNE-ECARTEE.", "category": "UNKNOWN"})
        await table.hear("LIGNE-PARTIELLE", "Alice", event_type="utterance.partial")
        await table.hear("Merlin", "Carole")
        await table.hear("Regarde qui a parlé en dernier", "Carole", gap=500)
        await run_agents(app)
        lines = model.calls[0]["user"]["repliques"]
        assert lines == ["Alice (Arin) : LIGNE-GARDEE.", "Alice (Arin) : Il pleut."]


async def test_lines_of_someone_who_withdrew_are_dropped_and_unknown_voices_stay(app, client, model):
    async with Live(app, client) as table:
        await open_to_provider(table, people=("Alice",))
        await table.hear("LIGNE-ALICE.", "Alice")
        await table.hear("LIGNE-JEAN-PIERRE.", "Jean Pierre")
        await table.hear("LIGNE-SANS-NOM.")
        await table.say("owner", "/ask qui a parlé ?")
        await run_agents(app)
        assert model.calls[0]["user"]["repliques"] == ["Alice (Arin) : LIGNE-ALICE.", "Inconnu : LIGNE-SANS-NOM."]
        assert (await table.read("Carole"))[-1]["data"]["context_lines"] == 2


async def test_nothing_left_after_the_withdrawals_is_said_discreetly(app, client, model):
    async with Live(app, client) as table:
        await open_to_provider(table, people=())
        await table.hear("LIGNE-ALICE.", "Alice")
        await table.say("owner", "/ask qui a parlé ?")
        await run_agents(app)
        assert model.calls == []  # nothing left to send
        assert (await table.read("owner"))[-1]["kind"] == "system"
        assert not [row for row in await table.read("Carole") if row["kind"] == "rule_answer"]


async def test_without_the_opt_in_nothing_leaves_and_the_asker_alone_is_told(app, client, model):
    async with Live(app, client) as table:
        await open_to_provider(table, opt_in=False)
        await table.hear("Il pleut.", "Alice")
        await table.hear("Merlin, regarde qui a parlé ?", "Carole")
        await run_agents(app)
        assert model.calls == []
        told = (await table.read("Carole"))[-1]
        assert told["kind"] == "system" and "relire" in told["body"]
        assert told["id"] not in {row["id"] for row in await table.read("Alice")}


async def test_the_cloud_off_falls_back_to_the_local_host_with_every_line(app, client, monkeypatch):
    calls = []

    class Host:
        async def rpc(self, kind, payload, timeout=None):
            calls.append((kind, payload))
            return {"answer": "Personne d'inconnu.", "sources": [], "model": "local"}

    async with Live(app, client) as table:
        monkeypatch.setattr(app.state.hosts, "get", lambda _: Host())
        async with app.state.db.sessions() as db:
            session = await db.get(m.Session, table.session)
            session.settings_json = {**session.settings_json, "compute_mode": "local_host"}
            await db.commit()
        await table.hear("Il pleut.", "Alice")
        await table.hear("LIGNE-SANS-NOM.")
        await table.say("Carole", "/ask 5 qui a parlé ?")
        await run_agents(app)
        kind, payload = calls[0]  # the cloud is off in these tests: the host reads everything
        assert kind == "assistant" and "n'invente rien" in payload["question"] and "qui a parlé ?" in payload["question"]
        assert [row["text"] for row in payload["excerpts"]] == ["Alice (Arin) : Il pleut.", "Inconnu : LIGNE-SANS-NOM."]
        answer = (await table.read("Carole"))[-1]
        assert answer["kind"] == "rule_answer" and answer["data"]["context_lines"] == 2


async def test_nothing_to_read_is_said_discreetly(app, client):
    async with Live(app, client) as table:
        await table.say("Carole", "/ask qui a parlé ?")
        await run_agents(app)
        told = (await table.read("Carole"))[-1]
        assert told["kind"] == "system" and "aucune réplique" in told["body"]


async def test_an_unattributed_asker_gets_a_public_answer_or_nothing(app, client, model):
    async with Live(app, client) as table:
        await open_to_provider(table)
        await table.hear("Il pleut.", "Alice")
        await table.hear("Merlin, regarde qui a parlé ?")
        await run_agents(app)
        assert (await table.read("Carole"))[-1]["data"]["context_lines"] == 1


async def test_written_regarde_and_ask_usage(app, client, model):
    async with Live(app, client) as table:
        await open_to_provider(table)
        await table.hear("Il pleut.", "Alice")
        asked = await table.say("Carole", "Merlin, regarde les 3 derniers dialogues et dis-moi qui a parlé")
        assert asked["kind"] == "rule_question" and asked["body"] == "dis-moi qui a parlé"
        assert "Posez" in (await table.say("Carole", "/ask"))["body"]
        assert "/ask" in (await table.say("Carole", "/help"))["body"]
        assert [job.agent for job in await table.jobs()] == ["transcript:3"]


async def test_the_order_fires_once_and_the_revision_keeps_it(app, client, model):
    async with Live(app, client) as table:
        await open_to_provider(table)
        await table.hear("Il pleut.", "Alice")
        utterance = await table.hear("Merlin, regarde qui a parlé ?", "Carole")
        await table.deliver("utterance.classification", utterance, revision=2, text="x", start_ms=table.clock - 1000,
                            end_ms=table.clock, person_id=table.ids["Carole"],
                            metadata={"pipeline": "table", "attribution": "presence"},
                            interpretation={"clean_text": "Autre texte.", "category": "RULES_MECHANICS"})
        await table.hear("Merlin, regarde qui a parlé ?", "Carole", gap=-900)  # second microphone
        await run_agents(app)
        assert len(model.calls) == 1 and len(await table.jobs()) == 1


@pytest.mark.parametrize("line", ["/rule Comment fonctionne la concentration ?", "Merlin, comment fonctionne la concentration ?"])
async def test_an_ordinary_question_carries_no_table_talk(app, client, model, line):
    async with Live(app, client) as table:
        await open_to_provider(table)
        await table.hear("LIGNE-SECRETE derrière la porte.", "Jean Pierre")
        await table.say("Alice", line)
        await run_agents(app)
        assert model.calls  # the rule agent asked the fake model
        assert "LIGNE-SECRETE" not in json.dumps(model.calls, ensure_ascii=False)


async def test_a_spoken_ordinary_question_carries_no_table_talk(app, client, model):
    async with Live(app, client) as table:
        await open_to_provider(table)
        await table.hear("LIGNE-SECRETE derrière la porte.", "Jean Pierre")
        await table.hear("Merlin, comment fonctionne la concentration ?", "Alice")
        await run_agents(app)
        assert model.calls and "LIGNE-SECRETE" not in json.dumps(model.calls, ensure_ascii=False)


async def test_the_ledger_keeps_no_words_of_an_answer_and_erasure_takes_it(app, client, model):
    model.answer = "REPONSE-CITEE par Alice."
    async with Live(app, client) as table:
        await open_to_provider(table)
        await table.hear("Il pleut.", "Alice")
        await table.say("Carole", "/ask qui a parlé ?")
        await run_agents(app)
        assert "REPONSE-CITEE" in (await table.read("Carole"))[-1]["body"]
        assert "REPONSE-CITEE" not in (await client.get(table.base + "/events?after_seq=0")).text
        erased = await table.phones["Alice"].request("DELETE", "/api/v1/me", json={"confirmation": "SUPPRIMER"})
        assert erased.status_code == 204, erased.text
        assert not [row for row in await table.read("Carole") if "REPONSE-CITEE" in row["body"]]
        async with app.state.db.sessions() as db:
            assert not (await db.scalars(select(m.KnowledgeJob))).all()


async def test_nothing_read_reaches_the_logs(app, client, model, caplog):
    with caplog.at_level(logging.DEBUG):
        async with Live(app, client) as table:
            await open_to_provider(table)
            await table.hear("LIGNE-CONFIDENTIELLE.", "Alice")
            await table.say("Carole", "/ask qui a parlé ?")
            await run_agents(app)
    assert not [record.name for record in caplog.records
                if record.name != "aiosqlite" and "LIGNE-CONFIDENTIELLE" in record.getMessage()]


async def test_a_second_browser_is_no_reader(app, client):
    async with Table(app, client) as table:
        rolled = await table.say("Carole", "/save dex")
        async with phone(app) as stranger:
            assert (await stranger.get(table.base + "/chat")).status_code in {401, 404}
        assert rolled["kind"] == "save"
