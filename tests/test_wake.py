"""Merlin: a written or spoken line addressed by name asks a rule or orders the initiative."""
import logging
from datetime import timedelta
from uuid import uuid4

import pytest
from conftest import prepare
from dungeonbot import cloud_agents, wake
from dungeonbot import models as m
from dungeonbot.knowledge import claim_job, process_job
from dungeonbot.privacy import purge_chat_answers
from dungeonbot.security import now
from dungeonbot.wake import WakeCall, WakeListener, WakeName, parse_follow_up, parse_wake
from sqlalchemy import delete, select, update
from test_lobby_chat import Table, run_agents

ASKED = "Comment fonctionne la concentration ?"
PCM = b"\1\0" * 16000


class Live(Table):
    """The lobby of test_lobby_chat, started, with one microphone. `hear` is the worker delivering a line."""

    async def __aenter__(self):
        await super().__aenter__()
        self.device = await prepare(self.client, self.session)
        started = await self.client.post(self.base + "/start")
        assert started.status_code == 200, started.text
        self.clock = 0
        return self

    async def deliver(self, event_type, utterance, *, revision=1, status=200, **fields):
        event = {"schema_version": 1, "session_id": self.session, "event_type": event_type, "utterance_id": utterance,
                 "revision": revision, "idempotency_key": f"{event_type}:{utterance}:{revision}", "model_id": "test-ASR",
                 "start_ms": 0, "end_ms": 0, **fields}
        reply = await self.client.post("/internal/worker-events", json=event, headers={
            "Authorization": "Bearer " + self.app.state.config.service_secret})
        assert reply.status_code == status, reply.text
        return event

    async def hear(self, text, who=None, *, gap=10000, length=1000, event_type="utterance.final", stream=None):
        """One line, `gap` ms after the end of the previous one."""
        start = self.clock + gap
        self.clock = start + length
        utterance = str(uuid4())
        person = self.who(who)
        source = stream or self.device
        await self.deliver(event_type, utterance, text=text, start_ms=start, end_ms=self.clock, person_id=person,
                           primary_stream_id=source,
                           metadata={"pipeline": "table", "attribution": "presence"},
                           sources=[{"stream_id": source, "local_speaker_id": "0", "source_start_sample": start * 16,
                                     "source_end_sample": self.clock * 16}])
        return utterance

    def who(self, name):
        return self.ids[name] if name else None

    async def spoken(self, reader="Carole"):
        return [row for row in await self.read(reader) if row["kind"] in {"rule_question", "init", "system"}]

    async def jobs(self):
        async with self.app.state.db.sessions() as db:
            return list((await db.scalars(select(m.KnowledgeJob))).all())


# ---------------------------------------------------------------------------------------- the rule


@pytest.mark.parametrize("line, question", [
    ("Merlin, comment fonctionne la concentration ?", "comment fonctionne la concentration ?"),
    ("Merlin comment fonctionne la concentration", "comment fonctionne la concentration"),  # Whisper left no comma
    ("merlin combien de dégâts fait une boule de feu", "combien de dégâts fait une boule de feu"),
    ("Merlin pourquoi on a un désavantage ?", "pourquoi on a un désavantage ?"),
    ("Merlin, quelle est la portée ?", "quelle est la portée ?"),
    ("Merlin est-ce que je peux lancer deux sorts ?", "est-ce que je peux lancer deux sorts ?"),
    ("Merlin, est-ce qu'on peut courir ?", "est-ce qu'on peut courir ?"),
    ("Merlin c'est quoi un jet de sauvegarde", "c'est quoi un jet de sauvegarde"),
    ("Merlin ? Qu'est-ce que la concentration", "Qu'est-ce que la concentration"),
    ("Merlin, la portée d'une boule de feu ?", "la portée d'une boule de feu ?"),
    ("Merlin : peut-on se déplacer après une attaque", "peut-on se déplacer après une attaque"),
    ("Merlin, qui gagne à égalité", "qui gagne à égalité"),
    ("Merlin, rappelle-moi la portée", "rappelle-moi la portée"),
    ("Merlin, explique la concentration.", "explique la concentration."),
    ("Merlin, à quelle distance on entend ?", "à quelle distance on entend ?"),
    ("Hé Merlin, comment ça marche ?", "comment ça marche ?"),
    ("ok merlin comment ça marche", "comment ça marche"),
    ("Dis, Merlin, comment ça marche ?", "comment ça marche ?"),
    ("Hé dis Merlin, comment ça marche ?", "comment ça marche ?"),
    ("« Merlin, comment ça marche ? »", "comment ça marche ? »"),
    ("MERLIN, COMMENT ÇA MARCHE ?", "COMMENT ÇA MARCHE ?"),
])
def test_an_address_asks_a_rule(line, question):
    assert parse_wake(line) == WakeCall("rule", question)


@pytest.mark.parametrize("line", ["Merlin donne moi la règle du camouflage", "Merlin dis-moi la règle",
                                  "Merlin rappelle moi les règles du camouflage", "Merlin explique la règle"])
def test_an_order_for_a_rule_needs_no_pause(line):
    assert parse_wake(line).kind == "rule"


@pytest.mark.parametrize("line", ["Merlin donne moi ton épée", "Merlin dis bonjour", "Merlin montre la carte"])
def test_any_other_order_without_a_pause_is_table_talk(line):
    assert parse_wake(line) is None


@pytest.mark.parametrize("line", ["Merlin", "Merlain", "Merlaine", "MERLIN", "Mèrlin", "Mer-lin", "Mer lin"])
def test_every_spelling_is_the_name(line):
    assert parse_wake(line) == WakeCall("name")
    assert parse_wake(line + ", comment ça marche ?") == WakeCall("rule", "comment ça marche ?")


@pytest.mark.parametrize("line", ["Merlin ?", "Merlin...", "Merlin !", "Hé Merlin,", "Ok, Merlin."])
def test_a_lone_name_waits_for_the_rest(line):
    assert parse_wake(line) == WakeCall("name")


@pytest.mark.parametrize("line", [
    "Merlin, lance l'init", "Merlin lance l'init", "Merlin, lance l’init.", "Merlin, lance l init",
    "Merlin, lance l'initiative !", "Merlin, on lance l'init", "Merlin initiative", "Merlin, initiative",
    "Merlin, init", "Merlin, lancez l'initiative", "Merlin, fais l'initiative", "Hé Merlin, lance l'init",
    "Merlain lance l'initiative",
])
def test_an_initiative_order(line):
    assert parse_wake(line).kind == "init"


@pytest.mark.parametrize("line", [
    # Statements about the name.
    "Merlin est mort", "Merlin est mort.", "Merlin a dit que", "Merlin a dit que tu pouvais passer.",
    "Merlin dort", "Merlin lance un sort", "Merlin le magicien", "Merlin nous a trahis",
    # A question about Merlin, with no pause after the name.
    "Merlin est mort ?", "Merlin a dit quoi ?", "Merlin est-il mort ?", "Merlin a quelle arme ?",
    "Merlin qui dort", "Merlin que j'ai vu", "Merlin où il est", "Merlin quand il arrive",
    "Merlin est ce que je crois",
    # A pause alone is no question.
    "Merlin, il est mort.", "Merlin, tu exagères", "Merlin. Il est parti.", "Merlin, ou alors on part",
    "Merlin, je tente de crocheter la porte",
    # Not the bare name at the start.
    "L'oracle a dit que Merlin, comment ça marche ?", "le Merlin de la table", "Le Merlin, comment ça marche ?",
    "et Merlin, comment ça marche ?", "je pense que Merlin, comment ça marche", "Alors Merlin, comment ça marche ?",
    "Merlinou, comment ça marche ?", "Merlins comment ça marche", "L'Merlin, comment ça marche ?",
    "hé hé hé Merlin, comment ça marche ?",
    # Written forms that are something else.
    "@Merlin comment ça marche ?", "/merlin comment ça marche ?",
    # Plain table talk.
    "", "   ", "...", "Comment fonctionne la concentration ?", "lance l'init",
])
def test_table_talk_does_not_fire(line):
    assert parse_wake(line) is None


@pytest.mark.parametrize("line, kind", [
    ("Comment fonctionne la concentration", "rule"), ("La portée d'une boule de feu ?", "rule"),
    ("Qui commence ?", "rule"), ("Lance l'init", "init"), ("initiative", "init"),
])
def test_the_line_after_a_lone_name_must_read_as_a_request(line, kind):
    assert parse_follow_up(line).kind == kind


@pytest.mark.parametrize("line", ["Euh", "Il est mort.", "Le sorcier de la cour", "D'accord", ""])
def test_the_line_after_a_lone_name_stays_table_talk_otherwise(line):
    assert parse_follow_up(line) is None


def test_the_names_are_one_list_and_several_can_be_active(monkeypatch):
    monkeypatch.setattr(wake, "WAKE_NAMES", (*wake.WAKE_NAMES, WakeName("Oracle", ("oracle", "l'oracle-du-nord")),
                                             WakeName("Grimoire", ("grimoire",))))
    assert parse_wake("Merlin, comment ça marche ?").kind == "rule"
    assert parse_wake("Oracle, comment ça marche ?") == WakeCall("rule", "comment ça marche ?")
    assert parse_wake("Grimoire lance l'init").kind == "init"
    assert parse_wake("Grimoire") == WakeCall("name")
    for line in ("L'oracle dit que tu peux passer.", "l'oracle, comment ça marche ?", "le grimoire est ouvert",
                 "Le grimoire, comment ça marche ?", "Oracle est mort", "Grimoire est ouvert"):
        assert parse_wake(line) is None


def test_another_name_replaces_merlin_with_one_line(monkeypatch):
    monkeypatch.setattr(wake, "WAKE_NAMES", (WakeName("Oracle", ("oracle",)),))
    assert parse_wake("Merlin, comment ça marche ?") is None
    assert parse_wake("Oracle, comment ça marche ?").kind == "rule"


def test_the_listener_keeps_timestamps_only_and_stays_bounded():
    listener = WakeListener()
    for index in range(wake.WAKE_MEMORY * 3):
        listener.wait_for("session", f"person{index}", 0)
        listener.fire("session", f"person{index}", 0)
    assert len(listener.waiting) == wake.WAKE_MEMORY and len(listener.fired) == wake.WAKE_MEMORY
    assert {type(value) for value in [*listener.waiting.values(), *listener.fired.values()]} == {int}
    assert not listener.take("session", "person0", 0)  # the oldest was forgotten


def test_the_listener_window_and_cooldown():
    listener = WakeListener()
    listener.wait_for("s", "a", 1000)
    assert listener.take("s", "a", 9000) and not listener.take("s", "a", 9000)  # used once
    listener.wait_for("s", "a", 1000)
    assert not listener.take("s", "a", 9001)  # too late
    listener.wait_for("s", "a", 1000)
    assert listener.take("s", "a", 500)  # segments may overlap a little
    listener.wait_for("s", "a", 2000)
    assert not listener.take("s", "a", 500)  # much earlier: not the next line
    listener.fire("s", "a", 10000)
    assert listener.cooling("s", "a", 14999) and listener.cooling("s", "a", 9000)
    assert not listener.cooling("s", "a", 15000) and not listener.cooling("s", "b", 10000)
    assert not listener.cooling("other", "a", 10000)


# ----------------------------------------------------------------------------------------- written


async def test_written_question_acts_like_rule(app, client):
    async with Table(app, client) as table:
        question = await table.say("Alice", "Merlin, comment fonctionne la concentration ?")
        assert (question["kind"], question["sender_name"]) == ("rule_question", "Alice")
        assert question["body"] == "comment fonctionne la concentration ?"
        await run_agents(app)
        answers = [row for row in await table.read("Jean Pierre") if row["kind"] == "rule_answer"]
        assert answers and answers[0]["data"]["asker"] == "Alice (Arin)"


async def test_written_initiative_needs_the_gm_or_the_manager(app, client):
    async with Table(app, client) as table:
        refused = await table.say("Alice", "Merlin, lance l'init")
        assert refused["kind"] == "system" and "MJ" in refused["body"]
        assert refused["id"] not in {row["id"] for row in await table.read("Carole")}
        assert refused["id"] in {row["id"] for row in await table.read("Alice")}
        assert (await table.say("Carole", "Merlin, lance l'initiative"))["kind"] == "init"
        assert (await table.say("owner", "Merlin initiative"))["kind"] == "init"
        # The typed command stays open, as the owner asked.
        assert (await table.say("Alice", "/init"))["kind"] == "init"


@pytest.mark.parametrize("line", ["Merlin est mort", "Merlin a dit que tu passes", "Il a vu Merlin, comment ça va ?"])
async def test_written_table_talk_stays_a_message(app, client, line):
    async with Table(app, client) as table:
        said = await table.say("Alice", line)
        assert (said["kind"], said["body"]) == ("say", line)


async def test_a_whisper_never_fires(app, client):
    async with Table(app, client) as table:
        whisper = await table.say("Alice", "@Carole Merlin, comment ça marche ?")
        assert whisper["kind"] == "whisper" and whisper["body"] == "Merlin, comment ça marche ?"
        assert (await table.say("Alice", "@Merlin bonjour", status=422))
        async with app.state.db.sessions() as db:
            assert not (await db.scalars(select(m.KnowledgeJob))).all()


async def test_the_help_names_merlin_and_only_the_english_commands(app, client):
    async with Table(app, client) as table:
        shown = (await table.say("Alice", "/help"))["body"]
        assert "Merlin, ta question" in shown and "Merlin, lance l'init" in shown
        for command in ("/init", "/roll", "/me", "/npc Gobelin +2 x4", "/npc -Gobelin", "/npc -all", "/rule", "/who"):
            assert command in shown
        for alias in ("/pnj", "/regle", "/r?", "/qui", "/aide", "-tout"):
            assert alias not in shown
        assert (await table.say("Alice", "/aide"))["body"] == shown
        assert "/help" in (await table.say("Alice", "/nimporte"))["body"]


# ------------------------------------------------------------------------------------------ spoken


async def test_spoken_question_reaches_the_whole_table(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin, comment fonctionne la concentration ?", "Alice")
        rows = await table.spoken("Jean Pierre")
        assert [(row["kind"], row["sender_name"], row["body"]) for row in rows] == [
            ("rule_question", "Alice", "comment fonctionne la concentration ?")]
        assert rows[0]["sender_person_id"] == table.ids["Alice"]
        await run_agents(app)
        answers = [row for row in await table.read("Jean Pierre") if row["kind"] == "rule_answer"]
        assert len(answers) == 1 and answers[0]["data"]["asker"] == "Alice (Arin)"
        assert answers[0]["data"]["status"] == "answered"
        assert (await table.jobs())[0].person_id == table.ids["Alice"]


async def test_an_unattributed_question_is_answered_with_no_asker(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin, comment fonctionne la concentration ?")
        rows = await table.spoken()
        assert [(row["kind"], row["sender_name"], row["sender_person_id"]) for row in rows] == [
            ("rule_question", None, None)]
        await run_agents(app)
        answers = [row for row in await table.read("Carole") if row["kind"] == "rule_answer"]
        assert len(answers) == 1 and answers[0]["data"]["asker"] is None


@pytest.mark.parametrize("name", ["Merlin", "Merlain", "Merlaine", "MERLIN", "mer-lin"])
async def test_each_transcription_of_the_name_fires(app, client, name):
    async with Live(app, client) as table:
        await table.hear(f"{name}, comment fonctionne la concentration ?", "Alice")
        assert [row["kind"] for row in await table.spoken()] == ["rule_question"]


@pytest.mark.parametrize("line", ["Merlin est mort", "Merlin a dit que tu pouvais passer.", "Merlin est mort ?",
                                  "le sorcier Merlin, comment ça marche ?", "On demande à Merlin comment ça marche",
                                  "Merlin, il est parti.", ASKED])
async def test_table_talk_reaches_nobody(app, client, line):
    async with Live(app, client) as table:
        await table.hear(line, "Alice")
        assert await table.spoken() == []
        assert await table.jobs() == []


async def test_a_split_address_uses_the_next_line_of_the_same_speaker(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin.", "Alice")
        assert await table.spoken() == []
        await table.hear("Comment fonctionne la concentration ?", "Alice", gap=4000)
        rows = await table.spoken()
        assert [(row["kind"], row["sender_name"], row["body"]) for row in rows] == [("rule_question", "Alice", ASKED)]
        await run_agents(app)
        assert [row["data"]["status"] for row in await table.read("Carole") if row["kind"] == "rule_answer"] == ["answered"]
        # The name is used up: the next question of this speaker is table talk again.
        await table.hear("Comment on attaque ?", "Alice", gap=6000)
        assert len(await table.spoken()) == 1


async def test_a_split_initiative(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin", "Carole")
        await table.hear("Lance l'initiative", "Carole", gap=1000)
        assert [row["kind"] for row in await table.spoken()] == ["init"]


async def test_a_lone_name_does_not_catch_someone_else(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin", "Alice")
        await table.hear(ASKED, "Jean Pierre", gap=1000)
        assert await table.spoken() == [] and await table.jobs() == []
        await table.hear(ASKED, "Alice", gap=1000)  # still waiting: a third person spoke in between
        assert [row["sender_name"] for row in await table.spoken()] == ["Alice"]


async def test_a_lone_name_expires(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin", "Alice")
        await table.hear(ASKED, "Alice", gap=8001)
        assert await table.spoken() == [] and await table.jobs() == []


async def test_a_lone_name_followed_by_table_talk_sends_nothing(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin.", "Alice")  # "who did it?" answered aloud
        await table.hear("Il a disparu depuis trois jours.", "Alice", gap=1000)
        assert await table.spoken() == [] and await table.jobs() == []
        await table.hear(ASKED, "Alice", gap=1000)  # that was the next line: the name is used up
        assert await table.spoken() == []


async def test_an_unattributed_split_stays_on_its_microphone(app, client):
    async with Live(app, client) as table:
        other = (await client.post(table.base + "/devices", json={
            "name": "Second téléphone",
            "participant_ids": [(await client.get(table.base)).json()["own_participant_id"]]})).json()["id"]
        await table.hear("Merlin")
        await table.hear(ASKED, gap=1000, stream=other)
        assert await table.spoken() == []
        await table.hear("Merlin", gap=9000)
        await table.hear(ASKED, gap=1000)
        rows = await table.spoken()
        assert [(row["kind"], row["sender_name"]) for row in rows] == [("rule_question", None)]


async def test_revisions_do_not_fire_again_and_keep_the_job(app, client):
    async with Live(app, client) as table:
        utterance = await table.hear("Merlin, comment fonctionne la concentration ?", "Alice")
        span = {"start_ms": table.clock - 1000, "end_ms": table.clock, "person_id": table.ids["Alice"],
                "metadata": {"pipeline": "table", "attribution": "presence"}}
        # Curation rewrites the name and the text: the raw final decided, once.
        await table.deliver("utterance.classification", utterance, revision=2, text="concentration", **span,
                            interpretation={"clean_text": "Gros mot, la concentration.", "category": "RULES_MECHANICS"})
        await table.deliver("utterance.final", utterance, revision=3, text="Merlin, comment ça marche ?", **span)
        corrected = await client.patch(table.base + f"/utterances/{utterance}", json={
            "expected_revision": 3, "text": "Merlin, autre chose ?", "category": "RULES_MECHANICS"})
        assert corrected.status_code == 200, corrected.text
        assert [row["kind"] for row in await table.spoken()] == ["rule_question"]
        assert len(await table.jobs()) == 1
        await run_agents(app)
        rows = await table.read("Carole")
        assert [row["data"]["status"] for row in rows if row["kind"] == "rule_answer"] == ["answered"]


async def test_the_corrected_line_fires_when_the_raw_one_could_not(app, client):
    async with Live(app, client) as table:
        utterance = await table.hear("Merlin donne moi ton avis sur le camouflage", "Alice")
        assert await table.spoken() == []
        span = {"start_ms": table.clock - 1000, "end_ms": table.clock, "person_id": table.ids["Alice"],
                "metadata": {"pipeline": "table", "attribution": "presence"}}
        await table.deliver("utterance.classification", utterance, revision=2, text="camouflage", **span, interpretation={
            "clean_text": "Merlin, donne-moi ton avis sur le camouflage.", "category": "RULES_MECHANICS"})
        await table.deliver("utterance.classification", utterance, revision=3, text="camouflage", **span, interpretation={
            "clean_text": "Merlin, donne-moi ton avis sur le camouflage !", "category": "RULES_MECHANICS"})
        assert [row["kind"] for row in await table.spoken()] == ["rule_question"]
        assert len(await table.jobs()) == 1


async def test_a_corrected_table_talk_line_stays_silent(app, client):
    async with Live(app, client) as table:
        utterance = await table.hear("Merlin est mort", "Alice")
        await table.deliver("utterance.classification", utterance, revision=2, text="mort",
                            start_ms=table.clock - 1000, end_ms=table.clock, person_id=table.ids["Alice"],
                            metadata={"pipeline": "table", "attribution": "presence"},
                            interpretation={"clean_text": "Merlin est mort.", "category": "RULES_MECHANICS"})
        assert await table.spoken() == [] and await table.jobs() == []


async def test_a_redelivered_event_does_not_fire_again(app, client):
    async with Live(app, client) as table:
        utterance = await table.hear("Merlin, comment fonctionne la concentration ?", "Alice")
        await table.deliver("utterance.final", utterance, text="Merlin, comment fonctionne la concentration ?",
                            start_ms=table.clock - 1000, end_ms=table.clock, person_id=table.ids["Alice"],
                            metadata={"pipeline": "table", "attribution": "presence"})
        assert len(await table.spoken()) == 1


async def test_a_restart_does_not_fire_a_revision(app, client):
    async with Live(app, client) as table:
        utterance = await table.hear("Merlin, comment fonctionne la concentration ?", "Alice")
        app.state.wake = WakeListener()  # the API restarted between the final and its next revision
        await table.deliver("utterance.final", utterance, revision=2, text="Merlin, comment ça marche ?",
                            start_ms=table.clock - 1000, end_ms=table.clock, person_id=table.ids["Alice"],
                            metadata={"pipeline": "table", "attribution": "presence"})
        assert len(await table.spoken()) == 1 and len(await table.jobs()) == 1


async def test_a_late_replay_does_not_fire(app, client):
    async with Live(app, client) as table:
        async with app.state.db.sessions() as db:
            await db.execute(update(m.Session).where(m.Session.id == table.session)
                             .values(started_at=now() - timedelta(minutes=10)))
            await db.commit()
        await table.hear("Merlin, comment fonctionne la concentration ?", "Alice")
        await table.hear("Merlin, lance l'init", "Carole")
        assert await table.spoken() == [] and await table.jobs() == []


async def test_two_microphones_on_one_person_fire_once(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin, comment fonctionne la concentration ?", "Alice")
        await table.hear("Merlin, comment fonctionne la concentration", "Alice", gap=-900)
        assert len(await table.spoken()) == 1 and len(await table.jobs()) == 1
        await table.hear("Merlin, comment fonctionne l'attaque ?", "Alice", gap=5000)
        assert len(await table.spoken()) == 2


async def test_the_cooldown_is_per_person(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin, comment fonctionne la concentration ?", "Alice")
        await table.hear("Merlin, comment fonctionne l'attaque ?", "Jean Pierre", gap=100)
        assert [row["sender_name"] for row in await table.spoken()] == ["Alice", "Jean Pierre"]


async def test_a_superseded_utterance_does_not_fire_and_a_fired_job_follows_the_replacement(app, client):
    async with Live(app, client) as table:
        kept = await table.hear("Il pleut sur la route.", "Alice")
        gone = await table.hear("Merlin, comment fonctionne la concentration ?", "Alice", gap=1000)
        await table.deliver("utterance.superseded", gone, revision=2, metadata={"superseded_by": kept},
                            start_ms=table.clock - 1000, end_ms=table.clock)
        assert [job.utterance_id for job in await table.jobs()] == [kept]
        await run_agents(app)
        rows = await table.read("Carole")
        assert [row["kind"] for row in rows].count("rule_question") == 1
        assert [row["data"]["status"] for row in rows if row["kind"] == "rule_answer"] == ["answered"]


async def test_an_utterance_already_superseded_does_not_fire(app, client):
    async with Live(app, client) as table:
        kept = await table.hear("Il pleut sur la route.", "Alice")
        utterance = str(uuid4())
        await table.deliver("utterance.partial", utterance, text="Merlin", start_ms=20000, end_ms=21000)
        await table.deliver("utterance.superseded", utterance, revision=2, metadata={"superseded_by": kept},
                            start_ms=20000, end_ms=21000)
        await table.deliver("utterance.final", utterance, revision=3, text="Merlin, comment ça marche ?",
                            start_ms=20000, end_ms=21000, person_id=table.ids["Alice"],
                            metadata={"pipeline": "table", "attribution": "presence"})
        assert await table.spoken() == [] and await table.jobs() == []


async def test_a_partial_never_fires(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin, comment fonctionne la concentration ?", "Alice", event_type="utterance.partial")
        await table.hear("Merlin, lance l'init", "Carole", event_type="utterance.partial")
        assert await table.spoken() == [] and await table.jobs() == []
        await table.hear("Merlin", "Alice", event_type="utterance.partial")
        await table.hear(ASKED, "Alice", gap=1000)
        assert await table.spoken() == []


async def test_spoken_initiative_needs_the_gm_or_the_manager(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin, lance l'init", "Alice")
        refusal = await table.read("Alice")
        assert [(row["kind"], row["sender_name"]) for row in refusal] == [("system", None)]
        assert "MJ" in refusal[0]["body"]
        for other in ("Carole", "Jean Pierre", "owner"):
            assert await table.read(other) == []  # discreet: Alice alone sees it
        await table.hear("Merlin, lance l'initiative", "Carole")
        assert [row["kind"] for row in await table.spoken()] == ["init"]
        assert (await table.read("Alice"))[-1]["kind"] == "init"  # the result is for everybody


async def test_spoken_initiative_of_the_lobby_manager(app, client):
    async with Live(app, client) as table:
        table.ids["MJ"] = (await client.get("/api/v1/me")).json()["person"]["id"]
        await table.hear("Merlin, on lance l'init", "MJ")
        assert [row["kind"] for row in await table.spoken()] == ["init"]


async def test_a_seatless_role_is_no_gm_seat(app, client):
    async with Live(app, client) as table:
        async with app.state.db.sessions() as db:
            session = await db.get(m.Session, table.session)
            seats = [{**seat, "role": "player"} for seat in session.settings_json["table_seats"]]
            session.settings_json = {**session.settings_json, "table_seats": seats}
            await db.commit()
        await table.hear("Merlin, lance l'init", "Carole")
        assert [row["kind"] for row in await table.read("Carole")] == ["system"]


async def test_an_unattributed_initiative_is_refused_without_a_word(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin, lance l'init")
        for who in ("Alice", "Carole", "owner"):
            assert await table.read(who) == []


async def test_push_to_talk_initiative_is_refused_to_a_player_and_shortened(app, client):
    async with Table(app, client) as table:
        app.state.gpu.transcript = "Lance l'init"
        spoken = await table.phones["Alice"].post(table.base + "/knowledge/voice-question", content=PCM)
        assert spoken.status_code == 202, spoken.text
        rows = await table.read("Alice")
        assert [row["kind"] for row in rows] == ["system"] and await table.read("Carole") == []
        for line in ("Lance l'init", "initiative", "On lance l'init !", "Merlin, lance l'initiative"):
            app.state.gpu.transcript = line
            assert (await table.phones["Carole"].post(table.base + "/knowledge/voice-question", content=PCM)).status_code == 202
        assert [row["kind"] for row in await table.read("Carole")] == ["init"] * 4


async def test_push_to_talk_strips_the_name_from_a_question(app, client):
    async with Table(app, client) as table:
        app.state.gpu.transcript = "Merlin, comment fonctionne la concentration ?"
        await table.phones["Alice"].post(table.base + "/knowledge/voice-question", content=PCM)
        assert [row["body"] for row in await table.read("Carole")] == ["comment fonctionne la concentration ?"]


@pytest.mark.parametrize("action", ["pause", "stop"])
async def test_nothing_fires_outside_live(app, client, action):
    async with Live(app, client) as table:
        await table.hear("Merlin", "Alice")
        changed = await client.post(table.base + "/" + action)
        assert changed.status_code == 200, changed.text
        await table.hear(ASKED, "Alice", gap=1000)
        await table.hear("Merlin, comment fonctionne la concentration ?", "Alice")
        await table.hear("Merlin, lance l'init", "Carole")
        assert await table.spoken() == [] and await table.jobs() == []


async def test_the_plugin_switch_stops_both(app, client):
    async with Live(app, client) as table:
        version = (await client.get(table.base)).json()["version"]
        off = await client.patch(table.base + "/plugins", json={"expected_version": version, "enabled": {"knowledge": False}})
        assert off.status_code == 200, off.text
        await table.hear("Merlin, comment fonctionne la concentration ?", "Alice")
        await table.hear("Merlin, lance l'init", "Carole")
        assert await table.spoken() == [] and await table.jobs() == []


async def test_a_job_stops_when_the_plugin_is_turned_off_before_it_runs(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin, comment fonctionne la concentration ?", "Alice")
        version = (await client.get(table.base)).json()["version"]
        await client.patch(table.base + "/plugins", json={"expected_version": version, "enabled": {"knowledge": False}})
        await run_agents(app)
        assert [job.status for job in await table.jobs()] == ["obsolete"]


async def test_automatic_answers_do_not_double_a_question_asked_by_name(app, client):
    async with Live(app, client) as table:
        await client.put(table.base + "/knowledge/auto", json={"enabled": True})
        await table.hear("Merlin, comment fonctionne la concentration ?", "Alice")
        await table.hear("Merlin, comment fonctionne la concentration ?", "Alice", gap=-900)  # second microphone
        await table.hear("Merlin", "Jean Pierre")
        await table.hear(ASKED, "Jean Pierre", gap=1000)
        assert len(await table.jobs()) == 2
        # The other lines keep the automatic path of the lobby manager's switch.
        await table.hear("Comment fonctionne l'attaque ?", "Alice")
        assert len(await table.jobs()) == 3
        assert len([row for row in await table.spoken() if row["kind"] == "rule_question"]) == 2


async def test_a_withdrawn_consent_stops_the_job(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin, comment fonctionne la concentration ?", "Alice")
        await client.post("/api/v1/consents", json={"scope": "capture", "granted": False})
        await run_agents(app)
        assert [job.status for job in await table.jobs()] == ["obsolete"]
        assert not [row for row in await table.read("Carole") if row["kind"] == "rule_answer"]


async def run_with_cloud(app, table, monkeypatch, opt_in):
    calls = []

    async def answer(store, base, revision, question, agent, citations, tier="smart"):
        calls.append(question)
        return {"answer": "Réponse", "source_ids": [], "method": "llm_knowledge", "model": "fake", "citations": []}

    monkeypatch.setattr(cloud_agents, "enabled", lambda: True)
    monkeypatch.setattr(cloud_agents, "answer_question", answer)
    async with app.state.db.sessions() as db:
        session = await db.get(m.Session, table.session)
        session.settings_json = {**session.settings_json, "remote_llm_opt_in": opt_in}
        await db.commit()
    await table.hear("Il y a trois gobelins derrière la porte secrète.", "Jean Pierre")
    await table.hear("Merlin, comment fonctionne la concentration ?", "Alice")
    while identifier := await claim_job(app):
        await process_job(app, identifier)
    return calls


async def test_the_provider_gets_the_addressed_line_alone(app, client, monkeypatch):
    async with Live(app, client) as table:
        for scope in ("remote_llm",):
            await client.post("/api/v1/consents", json={"scope": scope, "granted": True})
        assert await run_with_cloud(app, table, monkeypatch, True) == ["comment fonctionne la concentration ?"]


async def test_without_the_opt_in_nothing_spoken_reaches_the_provider(app, client, monkeypatch):
    async with Live(app, client) as table:
        assert await run_with_cloud(app, table, monkeypatch, False) == []
        rows = [row for row in await table.read("Carole") if row["kind"] == "rule_answer"]
        assert len(rows) == 1  # answered from the local path instead


async def test_a_missing_remote_consent_stops_the_job_with_the_opt_in(app, client, monkeypatch):
    async with Live(app, client) as table:
        await client.post("/api/v1/consents", json={"scope": "remote_llm", "granted": False})
        async with app.state.db.sessions() as db:  # only the consent is gone: the microphone stays declared
            await db.execute(update(m.CaptureDevice).values(status="READY"))
            await db.commit()
        assert await run_with_cloud(app, table, monkeypatch, True) == []
        assert [job.status for job in await table.jobs()] == ["obsolete"]


async def test_an_erased_utterance_takes_its_question_along(app, client):
    async with Live(app, client) as table:
        await table.hear("Merlin, comment fonctionne la concentration ?")
        await run_agents(app)
        written = await table.say("Alice", "/rule Et la vision dans le noir ?")
        async with app.state.db.sessions() as db:
            await db.execute(delete(m.Utterance))
            await db.commit()
            await purge_chat_answers(db, [table.session])
            await db.commit()
        assert [row["id"] for row in await table.read("Carole") if row["kind"].startswith("rule_")] == [written["id"]]


async def test_transcripts_stay_out_of_the_logs(app, client, caplog):
    secret = "SECRET-CONCENTRATION-918"
    with caplog.at_level(logging.DEBUG):
        async with Live(app, client) as table:
            await table.hear(f"Merlin, comment fonctionne {secret} ?", "Alice")
            await table.hear(f"Merlin, lance l'init {secret}", "Alice")
            await table.hear("Merlin", "Alice")
            await table.hear(f"Comment {secret} ?", "Alice", gap=1000)
            await run_agents(app)
    # The SQLite driver prints every statement at DEBUG in this test database; PostgreSQL runs without it.
    assert not [record.name for record in caplog.records
                if record.name != "aiosqlite" and secret in record.getMessage()]
