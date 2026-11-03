"""Batched LLM curation (workstream C): flush policy, id mapping, validation, budget, fallbacks.

Fake LLM client only: no network, no real model.
"""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from dungeonbot_contracts.llm import LLMError
from dungeonbot_contracts.table_tuning import TableTuning
from dungeonbot_worker.curation import CurationBatcher, model_price
from dungeonbot_worker.table.types import Alternative, CurationItem, SpeakerCandidate

ALICE, BOB, GM = "pid-alice", "pid-bob", "pid-gm"
ROSTER = [
    {"person_id": ALICE, "name": "Alice", "character": "Elara", "role": "player"},
    {"person_id": BOB, "name": "Bob", "character": None, "role": "player"},
    {"person_id": GM, "name": "Robin", "character": None, "role": "gm"},
]


class FakeClient:
    """LLMClient stand-in: canned replies, cumulative token counters, concurrency probe."""

    enabled = True

    def __init__(self, handler=None, *, fast="claude-haiku-4-5-20251001", smart="claude-sonnet-4-6",
                 in_tokens=1000, out_tokens=200, delay=0.0):
        self.config = SimpleNamespace(fast_model=fast, smart_model=smart, provider="anthropic")
        self.handler = handler
        self.input_tokens = self.output_tokens = 0
        self.in_tokens, self.out_tokens, self.delay = in_tokens, out_tokens, delay
        self.calls: list[dict] = []
        self.active = self.max_active = 0

    async def chat(self, *, system, messages, tier="fast", max_tokens=1024, temperature=0.0, tools=None,
                   timeout=None, cache_system=True):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            payload = json.loads(messages[0]["content"])
            self.calls.append({"system": system, "payload": payload, "tier": tier, "max_tokens": max_tokens,
                               "timeout": timeout, "cache_system": cache_system})
            if self.delay:
                await asyncio.sleep(self.delay)
            self.input_tokens += self.in_tokens
            self.output_tokens += self.out_tokens
            reply = self.handler(payload) if self.handler else default_reply(payload)
            if isinstance(reply, Exception):
                raise reply
            text = reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
            model = self.config.smart_model if tier == "smart" else self.config.fast_model
            return SimpleNamespace(text=text, tool_calls=[], model=model, stop_reason="end_turn", raw_content=None)
        finally:
            self.active -= 1


def default_reply(payload, **overrides):
    items = []
    for entry in payload["lot"]:
        row = {"id": entry["id"], "text": entry["brut"], "speaker": entry.get("loc"),
               "category": "IN_CHARACTER", "confidence": 0.9, "needs_review": False, "discard": False}
        row.update(overrides.get(entry["id"], {}))
        items.append(row)
    return {"items": items}


def make_item(uid, text="je lance une boule de feu", *, person=ALICE, speakers=None, alts=(), revision=1,
              overlap=False):
    speakers = speakers if speakers is not None else [SpeakerCandidate(ALICE, 0.6, "presence"),
                                                      SpeakerCandidate(BOB, 0.4, "presence")]
    alternatives = [Alternative(f"phone-{index}", alt, -30.0 - index, 20.0, -0.4) for index, alt in enumerate(alts)]
    return CurationItem(uid, revision, 1000.0, 3500.0, text, alternatives, speakers, person, overlap,
                        time.monotonic())


def make_tuning(**values):
    base = {"cur_idle_ms": 100, "cur_max_wait_ms": 300, "cur_batch_max": 6, "cur_budget_usd_per_hour": 0,
            "cur_summary_every_s": 0}
    base.update(values)
    return TableTuning(**base)


class Harness:
    def __init__(self, client, **tuning):
        self.published = []
        self.client = client
        self.batcher = CurationBatcher("s1", client, self.publish, make_tuning(**tuning))
        self.batcher.update_context(roster=ROSTER, dictionary=["Elara", "Gobelin"])

    async def publish(self, result):
        self.published.append(result)

    def by_id(self):
        return {result.utterance_id: result for result in self.published}


async def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timeout waiting for condition"
        await asyncio.sleep(0.01)


# ---- flush policy ------------------------------------------------------------------------------
async def test_flush_by_count_is_immediate():
    harness = Harness(FakeClient(), cur_batch_max=3, cur_idle_ms=5000, cur_max_wait_ms=15000)
    await harness.batcher.start()
    for index in range(3):
        harness.batcher.add(make_item(f"u-{index}"))
    await wait_for(lambda: len(harness.published) == 3, timeout=1.5)  # far below idle / max wait
    assert len(harness.client.calls) == 1
    assert harness.batcher.metrics()["batches"] == 1
    await harness.batcher.close()


async def test_flush_by_idle_then_not_before():
    harness = Harness(FakeClient(), cur_idle_ms=300, cur_max_wait_ms=15000)
    await harness.batcher.start()
    harness.batcher.add(make_item("u-1"))
    await asyncio.sleep(0.1)
    assert not harness.published and harness.batcher.metrics()["pending"] == 1
    await wait_for(lambda: len(harness.published) == 1)
    assert harness.published[0].utterance_id == "u-1"
    await harness.batcher.close()


async def test_flush_by_max_wait_when_table_keeps_talking():
    harness = Harness(FakeClient(), cur_idle_ms=1000, cur_max_wait_ms=300, cur_batch_max=30)
    await harness.batcher.start()
    started = time.monotonic()
    index = 0
    while not harness.published and time.monotonic() - started < 2.0:
        harness.batcher.add(make_item(f"u-{index}"))  # the newest item never idles for 1 s
        index += 1
        await asyncio.sleep(0.05)
    assert harness.published, "max wait must flush although the table never went quiet"
    assert time.monotonic() - started < 1.5
    await harness.batcher.close()


async def test_single_call_in_flight_and_items_wait_for_next_batch():
    client = FakeClient(delay=0.25)
    harness = Harness(client, cur_batch_max=2, cur_idle_ms=100)
    await harness.batcher.start()
    for index in range(6):
        harness.batcher.add(make_item(f"u-{index}"))
    await wait_for(lambda: harness.batcher.metrics()["in_flight"])
    harness.batcher.add(make_item("late"))
    await harness.batcher.flush()
    assert client.max_active == 1
    assert len(harness.published) == 7
    assert [len(call["payload"]["lot"]) for call in client.calls][:3] == [2, 2, 2]
    await harness.batcher.close()


async def test_close_flushes_pending_and_stops():
    harness = Harness(FakeClient(), cur_idle_ms=5000, cur_max_wait_ms=15000)
    await harness.batcher.start()
    harness.batcher.add(make_item("u-1"))
    await harness.batcher.close()
    assert [result.utterance_id for result in harness.published] == ["u-1"]
    harness.batcher.add(make_item("u-2"))  # closed: ignored, never blocks
    assert harness.batcher.metrics()["pending"] == 0


async def test_per_utterance_mode_sends_batches_of_one_without_idle_delay():
    client = FakeClient()
    harness = Harness(client, cur_mode="per_utterance", cur_idle_ms=5000, cur_max_wait_ms=15000)
    await harness.batcher.start()
    harness.batcher.add(make_item("u-1"))
    await wait_for(lambda: len(harness.published) == 1, timeout=1.0)
    harness.batcher.add(make_item("u-2"))
    harness.batcher.add(make_item("u-3"))
    await harness.batcher.flush()
    assert [len(call["payload"]["lot"]) for call in client.calls] == [1, 1, 1]
    await harness.batcher.close()


async def test_mode_off_publishes_raw_fallback_without_llm_call():
    client = FakeClient()
    harness = Harness(client, cur_mode="off")
    await harness.batcher.start()
    harness.batcher.add(make_item("u-1", "texte brut"))
    await wait_for(lambda: harness.published, timeout=1.0)
    result = harness.published[0]
    assert (result.clean_text, result.category, result.needs_review) == ("texte brut", "UNKNOWN", True)
    assert result.model_id == "curation-off" and not client.calls
    await harness.batcher.close()


async def test_no_client_or_disabled_client_falls_back():
    published = []

    async def publish(result):
        published.append(result)

    batcher = CurationBatcher("s1", None, publish, make_tuning())
    batcher.add(make_item("u-1"))
    await batcher.flush()
    disabled = FakeClient()
    disabled.enabled = False
    other = CurationBatcher("s1", disabled, publish, make_tuning())
    other.add(make_item("u-2"))
    await other.flush()
    assert [result.utterance_id for result in published] == ["u-1", "u-2"]
    assert all(result.needs_review and result.category == "UNKNOWN" for result in published)
    assert not disabled.calls


# ---- prompt and id mapping ---------------------------------------------------------------------
async def test_short_ids_prompt_layout_and_mapping_back():
    def handler(payload):
        # answer in reverse order with the short ids of the prompt: the mapping must follow the ids
        return {"items": [{"id": entry["id"], "text": entry["brut"].upper(), "speaker": entry["cand"][-1]["p"],
                           "category": "rules_mechanics", "confidence": 0.8, "needs_review": False,
                           "discard": False} for entry in reversed(payload["lot"])]}

    client = FakeClient(handler)
    harness = Harness(client, cur_alternatives=2)
    harness.batcher.add(make_item("long-uuid-1", "je lance un d20",
                                  alts=["je lance un d vingt", "je lance un d20 euh", "x"]))
    harness.batcher.add(make_item("long-uuid-2", "dd quinze", person=BOB))
    await harness.batcher.flush()
    call = client.calls[0]
    assert call["tier"] == "fast" and call["cache_system"] is True
    assert call["max_tokens"] == 120 * 2 + 100
    assert call["timeout"] == min(10.0, 300 * 3 / 1000 + 4)
    # system prompt: stable, long enough for prompt caching (> 3000 chars), carries roster and lexicon
    system = call["system"]
    assert len(system) > 3000
    assert "p1 = Alice, joue le personnage Elara" in system and "MENEUR DE JEU" in system
    assert "Elara, Gobelin" in system
    assert ALICE not in system
    lot = call["payload"]["lot"]
    assert [entry["id"] for entry in lot] == ["u1", "u2"]
    assert lot[0]["cand"] == [{"p": "p1", "pr": 0.6}, {"p": "p2", "pr": 0.4}] and lot[0]["loc"] == "p1"
    assert len(lot[0]["alt"]) == 2  # cur_alternatives
    assert "long-uuid-1" not in json.dumps(call["payload"])
    results = harness.by_id()
    assert results["long-uuid-1"].clean_text == "JE LANCE UN D20"
    assert results["long-uuid-1"].category == "RULES_MECHANICS"
    assert results["long-uuid-1"].person_id == BOB and results["long-uuid-1"].speaker_changed
    assert results["long-uuid-2"].person_id == BOB and not results["long-uuid-2"].speaker_changed
    assert all(result.model_id == "claude-haiku-4-5-20251001" for result in harness.published)


async def test_alternatives_are_deduplicated_limited_and_filtered_ones_dropped():
    client = FakeClient()
    harness = Harness(client, cur_alternatives=1)
    item = make_item("u-1", "texte a", alts=["texte a", "texte b", "texte c"])
    item.alternatives[1].filtered = "hallucination"
    harness.batcher.add(item)
    await harness.batcher.flush()
    alts = client.calls[0]["payload"]["lot"][0].get("alt", [])
    assert [alt["x"] for alt in alts] == ["texte c"]  # same as brut -> skipped, filtered -> skipped


async def test_game_context_in_system_prompt_and_rolling_session_summary():
    clock = {"now": 1000.0}

    def handler(payload):
        if "repliques" in payload:  # summary call
            assert payload["resume_precedent"] == "" and len(payload["repliques"]) >= 8
            assert payload["repliques"][0].startswith("Alice (Elara): ")
            return "Scène : taverne du Poney. PNJ : Gundren Rocherond."
        return default_reply(payload)

    client = FakeClient(handler)
    batcher = CurationBatcher("s1", client, lambda result: asyncio.sleep(0), make_tuning(cur_summary_every_s=60),
                              clock=lambda: clock["now"])
    batcher.update_context(roster=ROSTER, dictionary=["Elara"], notes="PNJ : Gundren Rocherond, Sildar.")
    for index in range(9):
        batcher.add(make_item(f"u-{index}", f"phrase {index}"))
    await batcher.flush()
    assert "CONTEXTE DE LA PARTIE" in client.calls[0]["system"] and "Gundren Rocherond, Sildar" in client.calls[0]["system"]
    assert "resume" not in client.calls[0]["payload"]  # no summary yet
    assert batcher.summaries == 0  # less than 60 s since the start
    clock["now"] += 61
    batcher.add(make_item("u-10", "phrase 10"))
    await batcher.flush()
    await wait_for(lambda: batcher.summaries == 1)
    assert batcher.metrics()["summary"].startswith("Scène : taverne")
    batcher.add(make_item("u-11", "phrase 11"))
    await batcher.flush()
    assert client.calls[-1]["payload"]["resume"].startswith("Scène : taverne")
    assert list(client.calls[-1]["payload"])[0] == "resume"
    batcher.set_summary("")
    batcher.add(make_item("u-12"))
    await batcher.flush()
    assert "resume" not in client.calls[-1]["payload"]
    # summary disabled: never sent, never computed
    batcher.tuning = make_tuning(cur_summary_every_s=0)
    batcher.set_summary("x")
    batcher.add(make_item("u-13"))
    await batcher.flush()
    assert "resume" not in client.calls[-1]["payload"]
    await batcher.close()


async def test_history_is_sent_as_context_bounded_and_forget_clears_it():
    client = FakeClient()
    harness = Harness(client, cur_context_lines=2)
    for index in range(4):
        harness.batcher.add(make_item(f"u-{index}", f"phrase numero {index}"))
        await harness.batcher.flush()
    context = client.calls[-1]["payload"]["contexte"]  # context of the 4th call: lines 1 and 2 only
    assert [line["t"] for line in context] == ["phrase numero 1", "phrase numero 2"]
    assert context[0] == {"p": "p1", "t": "phrase numero 1", "c": "IN_CHARACTER"}
    harness.batcher.forget()
    harness.batcher.add(make_item("u-9"))
    await harness.batcher.flush()
    assert client.calls[-1]["payload"]["contexte"] == []


async def test_options_reflect_frozen_speaker_and_noise_marking_off():
    client = FakeClient()
    harness = Harness(client, cur_allow_speaker_change=False, cur_drop_noise=False)
    harness.batcher.add(make_item("u-1"))
    await harness.batcher.flush()
    assert client.calls[0]["payload"]["options"] == {"locuteur_fige": True, "ecarter": False}


# ---- validation --------------------------------------------------------------------------------
async def test_speaker_only_among_candidates():
    def handler(payload):
        # p3 = GM (not a candidate), p9 = unknown, "" = empty, full person id = accepted
        return default_reply(payload, u1={"speaker": "p3"}, u2={"speaker": "p9"}, u3={"speaker": ""},
                             u4={"speaker": BOB})

    harness = Harness(FakeClient(handler))
    for index in range(1, 5):
        harness.batcher.add(make_item(f"u-{index}"))  # candidates: Alice, Bob; attribution Alice
    await harness.batcher.flush()
    results = harness.by_id()
    assert results["u-1"].person_id == ALICE and not results["u-1"].speaker_changed
    assert results["u-2"].person_id == ALICE and not results["u-2"].speaker_changed
    assert results["u-3"].person_id == ALICE
    assert results["u-4"].person_id == BOB and results["u-4"].speaker_changed
    assert harness.batcher.metrics()["speaker_changes"] == 1


async def test_speaker_change_disabled_and_unattributed_item():
    def handler(payload):
        return default_reply(payload, u1={"speaker": "p2"}, u2={"speaker": "p2"})

    harness = Harness(FakeClient(handler), cur_allow_speaker_change=False)
    harness.batcher.add(make_item("u-1"))
    await harness.batcher.flush()
    assert harness.by_id()["u-1"].person_id == ALICE and not harness.by_id()["u-1"].speaker_changed

    harness2 = Harness(FakeClient(handler))
    anonymous = make_item("u-2", person=None, speakers=[SpeakerCandidate(None, 0.7, "presence"),
                                                        SpeakerCandidate(BOB, 0.3, "presence")])
    harness2.batcher.add(make_item("u-1"))  # keeps the numbering u1 / u2 of the handler
    harness2.batcher.add(anonymous)
    await harness2.batcher.flush()
    result = harness2.by_id()["u-2"]
    assert result.person_id == BOB and result.speaker_changed  # None -> a real candidate is allowed
    prompt = harness2.client.calls[0]["payload"]["lot"][1]
    assert prompt["loc"] is None and prompt["anonyme"] == 0.7 and prompt["cand"] == [{"p": "p2", "pr": 0.3}]


async def test_plausible_correction_against_any_alternative_else_raw_kept():
    def handler(payload):
        return default_reply(payload, u1={"text": "Je lance une boule de feu sur le gobelin."},
                             u2={"text": "Bonjour, ceci est une réponse complètement différente et longue"},
                             u3={"text": "je lance un d vingt pour percevoir"})

    harness = Harness(FakeClient(handler))
    harness.batcher.add(make_item("u-1", "je lance une boule de feu sur le gobelin euh"))
    harness.batcher.add(make_item("u-2", "on commande une pizza"))
    # plausible against the alternative only (the raw text shares too few words with the correction)
    harness.batcher.add(make_item("u-3", "jeu lance un deux vingt peur sans vœux",
                                  alts=["je lance un d vingt pour percevoir euh"]))
    await harness.batcher.flush()
    results = harness.by_id()
    assert results["u-1"].clean_text == "Je lance une boule de feu sur le gobelin." and results["u-1"].edits
    assert results["u-2"].clean_text == "on commande une pizza" and results["u-2"].needs_review
    assert results["u-3"].clean_text == "je lance un d vingt pour percevoir"
    assert harness.batcher.metrics()["rejected_rewrites"] == 1


async def test_unknown_category_confidence_and_review_flags():
    def handler(payload):
        return default_reply(payload, u1={"category": "BANANA"}, u2={"confidence": 0.2},
                             u3={"confidence": "n/a", "needs_review": True}, u4={"category": "gm_narration"})

    harness = Harness(FakeClient(handler))
    for index in range(1, 5):
        harness.batcher.add(make_item(f"u-{index}"))
    await harness.batcher.flush()
    results = harness.by_id()
    assert results["u-1"].category == "UNKNOWN" and results["u-1"].needs_review
    assert results["u-2"].needs_review and results["u-2"].confidence == 0.2
    assert results["u-3"].confidence == 0.5 and results["u-3"].needs_review
    assert results["u-4"].category == "GM_NARRATION" and not results["u-4"].needs_review


async def test_discard_flag_and_cur_drop_noise_off():
    def handler(payload):
        return default_reply(payload, u2={"discard": True})

    harness = Harness(FakeClient(handler))
    harness.batcher.add(make_item("u-1", "bonjour tout le monde"))
    harness.batcher.add(make_item("u-2", "bonjour tout le monde"))
    await harness.batcher.flush()
    results = harness.by_id()
    assert results["u-2"].discard and not results["u-1"].discard
    assert harness.batcher.metrics()["discarded"] == 1
    # a discarded line is not fed back as context
    harness.batcher.add(make_item("u-3"))
    await harness.batcher.flush()
    assert [line["t"] for line in harness.client.calls[-1]["payload"]["contexte"]] == ["bonjour tout le monde"]

    quiet = Harness(FakeClient(handler), cur_drop_noise=False)
    quiet.batcher.add(make_item("u-1"))
    quiet.batcher.add(make_item("u-2"))
    await quiet.batcher.flush()
    assert not quiet.by_id()["u-2"].discard


async def test_unknown_ids_ignored_and_missing_ids_get_fallback():
    def handler(payload):
        return {"items": [
            {"id": "u1", "text": "bonne reponse ici", "speaker": "p1", "category": "IN_CHARACTER", "confidence": 0.9},
            {"id": "zz", "text": "intrus", "category": "IN_CHARACTER", "confidence": 0.9},
            "not-a-dict",
        ]}

    harness = Harness(FakeClient(handler))
    harness.batcher.add(make_item("u-1", "bonne reponse ici"))
    harness.batcher.add(make_item("u-2", "reponse perdue"))
    await harness.batcher.flush()
    assert len(harness.published) == 2
    lost = harness.by_id()["u-2"]
    assert (lost.clean_text, lost.category, lost.needs_review, lost.model_id) == (
        "reponse perdue", "UNKNOWN", True, "curation-fallback")
    assert harness.by_id()["u-1"].category == "IN_CHARACTER"
    assert harness.batcher.metrics()["missing"] == 1


async def test_fenced_json_and_latency_stamped():
    def handler(payload):
        return "Voici :\n```json\n" + json.dumps(default_reply(payload)) + "\n```"

    harness = Harness(FakeClient(handler))
    item = make_item("u-1")
    item.created_monotonic = time.monotonic() - 1.0
    harness.batcher.add(item)
    await harness.batcher.flush()
    result = harness.published[0]
    assert result.category == "IN_CHARACTER" and result.latency_ms >= 1000
    assert harness.batcher.metrics()["latency_ms_p50"] >= 1000


# ---- failures ----------------------------------------------------------------------------------
@pytest.mark.parametrize("reply", [LLMError("http_529"), "pas du json du tout", {"items": "nope"}, TimeoutError()])
async def test_llm_error_or_bad_json_publishes_fallbacks_and_counts_failure(reply):
    harness = Harness(FakeClient(lambda payload: reply))
    harness.batcher.add(make_item("u-1", "texte secret du joueur"))
    harness.batcher.add(make_item("u-2", "autre texte secret"))
    await harness.batcher.flush()
    assert [result.clean_text for result in harness.published] == ["texte secret du joueur", "autre texte secret"]
    assert all(result.needs_review and result.category == "UNKNOWN" for result in harness.published)
    metrics = harness.batcher.metrics()
    assert metrics["failures"] == 1 and metrics["last_error"]
    assert "secret" not in metrics["last_error"] and len(metrics["last_error"]) <= 40
    # recovers on the next call
    harness.client.handler = None
    harness.batcher.add(make_item("u-3"))
    await harness.batcher.flush()
    assert harness.batcher.metrics()["last_error"] is None and harness.by_id()["u-3"].category == "IN_CHARACTER"


async def test_publish_error_does_not_lose_other_items_or_kill_the_loop():
    seen = []

    async def publish(result):
        seen.append(result.utterance_id)
        if result.utterance_id == "u-1":
            raise RuntimeError("downstream down")

    batcher = CurationBatcher("s1", FakeClient(), publish, make_tuning())
    await batcher.start()
    batcher.add(make_item("u-1"))
    batcher.add(make_item("u-2"))
    await batcher.flush()
    assert seen == ["u-1", "u-2"]
    batcher.add(make_item("u-3"))
    await batcher.flush()
    assert seen[-1] == "u-3" and batcher.metrics()["publish_errors"] == 1
    await batcher.close()


# ---- supersede / forget ------------------------------------------------------------------------
async def test_supersede_removes_pending_item_only():
    harness = Harness(FakeClient(), cur_idle_ms=5000, cur_max_wait_ms=15000)
    harness.batcher.add(make_item("u-1"))
    harness.batcher.add(make_item("u-2"))
    harness.batcher.supersede("u-1")
    harness.batcher.supersede("unknown")
    assert harness.batcher.metrics()["pending"] == 1
    await harness.batcher.flush()
    assert [result.utterance_id for result in harness.published] == ["u-2"]


async def test_new_revision_of_pending_utterance_replaces_the_old_one():
    harness = Harness(FakeClient())
    harness.batcher.add(make_item("u-1", "ancien texte", revision=1))
    harness.batcher.add(make_item("u-1", "nouveau texte", revision=2))
    await harness.batcher.flush()
    assert len(harness.published) == 1 and harness.published[0].source_revision == 2


async def test_forget_drops_pending_without_publishing():
    harness = Harness(FakeClient(), cur_idle_ms=5000, cur_max_wait_ms=15000)
    await harness.batcher.start()
    harness.batcher.add(make_item("u-1"))
    harness.batcher.forget()
    await harness.batcher.flush()
    assert not harness.published and harness.batcher.metrics()["pending"] == 0
    await harness.batcher.close()


async def test_forget_during_in_flight_call_publishes_nothing():
    client = FakeClient(delay=0.3)
    harness = Harness(client, cur_batch_max=1)
    await harness.batcher.start()
    harness.batcher.add(make_item("u-1"))
    await wait_for(lambda: client.calls)
    harness.batcher.forget()  # erase while the call is running
    await harness.batcher.flush()
    assert not harness.published
    harness.batcher.add(make_item("u-2"))
    await harness.batcher.flush()
    assert [result.utterance_id for result in harness.published] == ["u-2"]
    assert harness.client.calls[-1]["payload"]["contexte"] == []
    await harness.batcher.close()


# ---- budget / metrics --------------------------------------------------------------------------
def test_model_prices():
    assert model_price("claude-haiku-4-5-20251001") == (1.0, 5.0)
    assert model_price("some-HAIKU-thing") == (1.0, 5.0)
    assert model_price("claude-sonnet-4-6") == (3.0, 15.0)
    assert model_price("claude-opus-4") == (15.0, 75.0)
    assert model_price("gpt-4.1-mini") == (3.0, 15.0)


async def test_cost_accounting_from_token_deltas_and_tier_model():
    client = FakeClient(in_tokens=1_000_000, out_tokens=100_000)
    harness = Harness(client, cur_tier="smart")
    # another session sharing the client already used tokens: only the delta of the call counts
    client.input_tokens, client.output_tokens = 5_000_000, 5_000_000
    harness.batcher.add(make_item("u-1"))
    await harness.batcher.flush()
    metrics = harness.batcher.metrics()
    assert client.calls[0]["tier"] == "smart" and metrics["model"] == "claude-sonnet-4-6"
    assert metrics["input_tokens"] == 1_000_000 and metrics["output_tokens"] == 100_000
    assert metrics["cost_usd"] == pytest.approx(3.0 + 1.5)
    assert metrics["cost_usd_per_hour"] == pytest.approx(4.5)
    assert harness.published[0].model_id == "claude-sonnet-4-6"


async def test_budget_pause_publishes_fallbacks_without_calling_then_resumes():
    clock = {"now": 1000.0}
    client = FakeClient(in_tokens=1_000_000, out_tokens=200_000)  # haiku: $1 + $1 = $2 per call
    published = []

    async def publish(result):
        published.append(result)

    batcher = CurationBatcher("s1", client, publish, make_tuning(cur_budget_usd_per_hour=3.0),
                              clock=lambda: clock["now"])
    batcher.update_context(roster=ROSTER, dictionary=[])

    def item(uid):
        value = make_item(uid)
        value.created_monotonic = clock["now"]
        return value

    batcher.add(item("u-1"))
    await batcher.flush()
    batcher.add(item("u-2"))
    await batcher.flush()  # second call -> $4 >= $3
    assert len(client.calls) == 2 and batcher.metrics()["paused_budget"]
    clock["now"] += 10
    batcher.add(item("u-3"))
    await batcher.flush()
    assert len(client.calls) == 2  # no LLM call while paused
    assert published[-1].model_id == "curation-paused" and published[-1].category == "UNKNOWN"
    assert published[-1].clean_text == make_item("x").text
    clock["now"] += 3600 + 1  # the window drops below the budget
    metrics = batcher.metrics()
    assert not metrics["paused_budget"] and metrics["cost_usd_per_hour"] == 0.0
    batcher.add(item("u-4"))
    await batcher.flush()
    assert len(client.calls) == 3 and published[-1].model_id == "claude-haiku-4-5-20251001"


async def test_budget_zero_means_unlimited():
    client = FakeClient(in_tokens=50_000_000, out_tokens=0)
    harness = Harness(client, cur_budget_usd_per_hour=0)
    for index in range(3):
        harness.batcher.add(make_item(f"u-{index}"))
        await harness.batcher.flush()
    assert len(client.calls) == 3 and not harness.batcher.metrics()["paused_budget"]


async def test_metrics_keys_match_the_status_spec():
    harness = Harness(FakeClient())
    harness.batcher.add(make_item("u-1"))
    await harness.batcher.flush()
    metrics = harness.batcher.metrics()
    spec = {"mode", "tier", "model", "pending", "in_flight", "batches", "items", "failures", "input_tokens",
            "output_tokens", "cost_usd", "cost_usd_per_hour", "paused_budget", "latency_ms_p50", "speaker_changes",
            "discarded", "rejected_rewrites", "last_error"}
    assert spec <= set(metrics)
    assert metrics["mode"] == "batch" and metrics["tier"] == "fast" and metrics["batches"] == 1
    assert metrics["items"] == 1 and metrics["pending"] == 0 and metrics["in_flight"] is False
    json.dumps(metrics)  # JSON-serializable for the status endpoint


async def test_update_tuning_applies_live_and_trims_history():
    client = FakeClient()
    harness = Harness(client, cur_context_lines=5, cur_batch_max=6, cur_idle_ms=5000, cur_max_wait_ms=15000)
    await harness.batcher.start()
    for index in range(4):
        harness.batcher.add(make_item(f"u-{index}", f"phrase {index}"))
    await harness.batcher.flush()
    harness.batcher.update_tuning(make_tuning(cur_context_lines=1, cur_batch_max=1, cur_tier="smart"))
    harness.batcher.add(make_item("u-9"))
    await wait_for(lambda: len(client.calls) == 2, timeout=1.5)  # batch_max=1 now: no idle wait
    assert client.calls[-1]["tier"] == "smart"
    assert [line["t"] for line in client.calls[-1]["payload"]["contexte"]] == ["phrase 3"]
    await harness.batcher.close()
