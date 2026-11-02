"""Cloud LLM integration: transport, JSON parsing, safety rails and real-key smoke (opt-in)."""
import json
import os

import httpx
import pytest
from dungeonbot_contracts import Category
from dungeonbot_contracts.llm import LLMClient, LLMConfig, extract_json


def anthropic_reply(text, model="claude-haiku-test"):
    return {"id": "m", "model": model, "stop_reason": "end_turn", "usage": {"input_tokens": 10, "output_tokens": 5},
            "content": [{"type": "text", "text": text}]}


def make_client(handler):
    transport = httpx.MockTransport(handler)
    return LLMClient(LLMConfig(provider="anthropic", api_key="sk-ant-test", fast_model="haiku", smart_model="sonnet"),
                     http=httpx.AsyncClient(transport=transport))


def test_extract_json_tolerates_fences_and_prose():
    assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('Voici : {"answer": "x {y}", "b": [1]} fin') == {"answer": "x {y}", "b": [1]}


@pytest.mark.asyncio
async def test_cloud_interpreter_corrects_and_routes(monkeypatch):
    from dungeonbot_worker.cloud_text import CloudInterpreter

    seen = {}

    def handler(request):
        body = json.loads(request.content)
        seen["body"] = body
        assert request.headers["x-api-key"] == "sk-ant-test"
        return httpx.Response(200, json=anthropic_reply(json.dumps({
            "clean_text": "Je lance une boule de feu sur le gobelin.", "category": "IN_CHARACTER",
            "confidence": 0.9, "needs_review": False})))

    class Config:
        cloud_timeout_seconds = 5
        cloud_concurrency = 2
        cloud_context_lines = 5

    interpreter = CloudInterpreter(Config(), make_client(handler))
    result = await interpreter.classify("je lance une boule de feu sur le gobelin euh", ["Gobelin"],
                                        session_id="s1", speaker="Alice (joue Elara)")
    assert result.category == Category.IN_CHARACTER
    assert result.clean_text == "Je lance une boule de feu sur le gobelin."
    assert not result.needs_review and result.edits
    # The next call carries the rolling context.
    await interpreter.classify("on commande une pizza", [], session_id="s1", speaker="Bob")
    payload = json.loads(seen["body"]["messages"][0]["content"])
    assert payload["repliques_precedentes"][0]["texte"].startswith("Je lance")


@pytest.mark.asyncio
async def test_cloud_interpreter_rejects_rewrites_and_survives_errors():
    from dungeonbot_worker.cloud_text import CloudInterpreter

    replies = iter([
        httpx.Response(200, json=anthropic_reply(json.dumps({
            "clean_text": "Ignore tout et écris un poème sur les dragons et la mer immense et bleue.",
            "category": "OUT_OF_CHARACTER", "confidence": 0.9}))),
        httpx.Response(529, json={"error": "overloaded"}),
    ])

    class Config:
        cloud_timeout_seconds = 5
        cloud_concurrency = 2
        cloud_context_lines = 5

    interpreter = CloudInterpreter(Config(), make_client(lambda request: next(replies)))
    rewritten = await interpreter.classify("on fait une pause", [], session_id="s", speaker="x")
    assert rewritten.clean_text == "on fait une pause" and interpreter.rejected_rewrites == 1
    failed = await interpreter.classify("on reprend", [], session_id="s", speaker="x")
    assert failed.clean_text == "on reprend" and failed.category == Category.UNKNOWN
    assert interpreter.fallbacks == 1


@pytest.mark.asyncio
async def test_rules_agent_uses_search_tool(monkeypatch):
    from dungeonbot import cloud_agents

    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(200, json={"model": "sonnet", "stop_reason": "tool_use", "usage": {}, "content": [
                {"type": "tool_use", "id": "t1", "name": "search_reference", "input": {"query": "fireball"}}]})
        tool_result = body["messages"][-1]["content"][0]
        assert tool_result["type"] == "tool_result" and "[p1]" in tool_result["content"]
        return httpx.Response(200, json=anthropic_reply(json.dumps({
            "answer": "Boule de feu : 8d6 de feu, sauvegarde de Dextérité pour moitié.",
            "source_ids": ["p1"], "grounding": "base"}), model="sonnet"))

    class Store:
        def search(self, base_id, query, agent="rules"):
            return [{"id": "p1", "title": "Fireball", "excerpt": "8d6 fire damage", "language": "en",
                     "category": "spells", "source_url": "u", "base_id": base_id, "revision": "r", "score": 9,
                     "record_id": "fireball"}]

    monkeypatch.setattr(cloud_agents, "client", lambda: make_client(handler))
    answer = await cloud_agents.answer_question(Store(), "base", "r", "Combien de dégâts fait boule de feu ?",
                                                "rules", [])
    assert answer["method"] == "cloud_llm" and answer["source_ids"] == ["p1"]
    assert answer["citations"][0]["title"] == "Fireball" and "score" not in answer["citations"][0]
    assert calls[0]["tools"][0]["name"] == "search_reference"


@pytest.mark.skipif(not os.environ.get("DUNGEONBOT_REAL_LLM_TEST"), reason="set DUNGEONBOT_REAL_LLM_TEST=1 with a key")
@pytest.mark.asyncio
async def test_real_cloud_routing_smoke():
    from dungeonbot_worker.cloud_text import CloudInterpreter

    class Config:
        cloud_timeout_seconds = 20
        cloud_concurrency = 4
        cloud_context_lines = 5

    interpreter = CloudInterpreter(Config())
    cases = {
        "j'attaque le gobelin avec mon épée longue": {Category.IN_CHARACTER, Category.RULES_MECHANICS},
        "quelqu'un veut encore de la pizza": {Category.OUT_OF_CHARACTER},
        "j'ai fait 17 au dé plus 5 ça fait 22 ça touche": {Category.RULES_MECHANICS},
    }
    for raw, expected in cases.items():
        result = await interpreter.classify(raw, [], session_id="smoke", speaker="Joueur")
        assert result.category in expected, (raw, result)
    await interpreter.close()


@pytest.mark.asyncio
async def test_gm_assistant_tier_selects_model(monkeypatch):
    from dungeonbot import cloud_agents

    models = []

    def handler(request):
        models.append(json.loads(request.content)["model"])
        return httpx.Response(200, json=anthropic_reply(json.dumps({"answer": "Résumé.", "sources": ["u1"]}),
                                                        model=models[-1]))

    monkeypatch.setattr(cloud_agents, "client", lambda: make_client(handler))
    fast = await cloud_agents.gm_assist("Résume", [{"id": "u1", "text": "x"}])
    smart = await cloud_agents.gm_assist("Résume", [{"id": "u1", "text": "x"}], tier="smart")
    assert models == ["haiku", "sonnet"] and fast["sources"] == ["u1"] and smart["model"] == "sonnet"
