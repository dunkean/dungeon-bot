import json

import httpx
from dungeonbot_contracts import Interpretation
from dungeonbot_worker.classification import Classifier
from dungeonbot_worker.config import WorkerSettings


def classifier():
    return Classifier(WorkerSettings(app_mode="test", llm_provider="local", llm_model="test-model"))


async def test_model_probe_and_structured_response_are_distinct_from_configuration():
    engine = classifier()
    await engine.http.aclose()

    def respond(request):
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "test-model"}]})
        body = json.loads(request.content)
        assert body["response_format"]["json_schema"]["schema"]["additionalProperties"] is False
        assert "maxLength" not in body["response_format"]["json_schema"]["schema"]["properties"]["clean_text"]
        result = Interpretation(clean_text="Euh, je perds -2 points.", category="RULES_MECHANICS")
        return httpx.Response(200, json={"choices": [{"message": {"content": result.model_dump_json()}}]})

    engine.http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        assert engine.health()["available"] is False
        await engine.probe()
        assert engine.health()["available"] is True
        result = await engine.classify("Euh je perds -2 points", [])
        assert result.category == "RULES_MECHANICS"
        assert result.edits == ["Ponctuation et/ou casse uniquement"]
        assert engine.health()["accepted"] == 1
        assert engine.health()["fallbacks"] == 0
    finally:
        await engine.close()


async def test_unsafe_response_preserves_raw_and_reports_degraded_classification():
    engine = classifier()
    await engine.http.aclose()
    unsafe = Interpretation(clean_text="Je gagne 2 points.")
    engine.http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"choices": [{"message": {"content": unsafe.model_dump_json()}}]})
        )
    )
    try:
        result = await engine.classify("Je perds -2 points", [])
        assert result.clean_text == "Je perds -2 points"
        assert result.category == "UNKNOWN"
        assert engine.health()["failure"] == "unsafe_cleanup"
        assert engine.health()["accepted"] == 0
        assert engine.health()["fallbacks"] == 1
    finally:
        await engine.close()


async def test_remote_probe_and_classification_without_session_opt_in_send_nothing():
    engine = Classifier(
        WorkerSettings(
            app_mode="test", llm_provider="remote", remote_llm_enabled=True, remote_llm_provider_label="test"
        )
    )
    await engine.http.aclose()

    def forbidden(_):
        raise AssertionError("No remote request is authorized by server configuration alone")

    engine.http = httpx.AsyncClient(transport=httpx.MockTransport(forbidden))
    try:
        await engine.probe()
        result = await engine.classify("Je tente de crocheter", [])
        assert result.category == "UNKNOWN"
        assert engine.health()["available"] is False
    finally:
        await engine.close()
