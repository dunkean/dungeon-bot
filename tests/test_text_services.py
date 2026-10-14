import json
from uuid import UUID, uuid4

import httpx
import pytest
from conftest import lobby, prepare
from dungeonbot_contracts import Interpretation
from dungeonbot_contracts.text import CorrectionResult, TextRequest
from dungeonbot_text.apps import create_app
from dungeonbot_text.config import TextSettings
from dungeonbot_text.providers import INTENTS, SCOPES, CorrectionGateway, OpenJevGateway
from dungeonbot_worker.classification import Classifier
from dungeonbot_worker.config import WorkerSettings


def request(**changes):
    return TextRequest(source={"session_id": uuid4(), "utterance_id": uuid4(), "source_revision": 3},
                       raw_text="Combien de dégâts inflige ce sort", text="Combien de dégâts inflige ce sort",
                       themes=["combat", "magie"], **changes)


def configuration(**changes):
    return TextSettings(_env_file=None, service_secret="s" * 40, correction_provider="local", correction_model="test-llm",
                        routing_provider="local", **changes)


def choice(label, options, probability=0.94):
    return {"type": "choice", "choice": label,
            "probabilities": {option: probability if option == label else (1 - probability) / (len(options) - 1) for option in options}}


def answers(scope="OUT_OF_GAME", intent="RULES_QUESTION", probability=0.94):
    return {"scope": choice(scope, SCOPES, probability), "intent": choice(intent, INTENTS, probability),
            "theme_0": {"type": "noul", "noul": 0.92}, "theme_1": {"type": "noul", "noul": 0.96}}


async def mock_http(engine, handler):
    await engine.http.aclose()
    engine.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("adapter", ["openai_chat", "json_http"])
async def test_correction_adapters_preserve_provenance_and_never_classify(adapter):
    engine = CorrectionGateway(configuration(correction_adapter=adapter))
    item = request()
    def respond(req):
        payload = json.loads(req.content)
        if adapter == "openai_chat":
            assert set(payload["response_format"]["json_schema"]["schema"]["properties"]) == {"clean_text"}
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"clean_text": item.raw_text + " ?"})}}]})
        assert payload["raw_text"] == item.raw_text and "source" not in payload
        return httpx.Response(200, json={"clean_text": item.raw_text + " ?"})
    await mock_http(engine, respond)
    try:
        result = await engine.correct(item)
        assert result.source == item.source and result.status == "accepted"
        assert result.text == item.raw_text + " ?"
        assert "category" not in result.model_dump() and "routing" not in result.model_dump()
    finally:
        await engine.close()


async def test_correction_refuses_numeric_or_factual_changes():
    engine = CorrectionGateway(configuration(correction_adapter="json_http"))
    item = request().model_copy(update={"raw_text": "Je perds -2 points", "text": "Je perds -2 points"})
    await mock_http(engine, lambda req: httpx.Response(200, json={"clean_text": "Je gagne 2 points."}))
    try:
        result = await engine.correct(item)
        assert result.status == "rejected" and result.text == item.raw_text
    finally:
        await engine.close()


async def test_openjev_orthogonal_scope_intent_multitheme_and_future_rules_rag():
    engine = OpenJevGateway(configuration())
    item = request()
    def respond(req):
        assert req.url.path == "/v1/systemone"
        payload = json.loads(req.content)
        assert payload["state"] == {"text": item.text}
        assert set(payload["questions"]) == {"scope", "intent", "theme_0", "theme_1"}
        return httpx.Response(200, json={"answers": answers()})
    await mock_http(engine, respond)
    try:
        result = await engine.route(item)
        assert result.scope.label == "OUT_OF_GAME" and result.intent.label == "RULES_QUESTION"
        assert [theme.label for theme in result.themes] == ["combat", "magie"]
        assert result.rag_candidate.target == "rules" and result.rag_candidate.source == item.source
        assert result.rag_candidate.query == item.text and result.rag_candidate.requires_access_check
    finally:
        await engine.close()


@pytest.mark.parametrize("intent", ["RULES_STATEMENT", "GAME_ACTION", "LOGISTICS"])
async def test_statements_actions_and_logistics_do_not_trigger_answers(intent):
    engine = OpenJevGateway(configuration())
    await mock_http(engine, lambda req: httpx.Response(200, json={"answers": answers(intent=intent)}))
    try:
        result = await engine.route(request())
        assert result.intent.label == intent and result.rag_candidate is None
    finally:
        await engine.close()


@pytest.mark.parametrize("mutation", ["low_probability", "winner_mismatch", "invalid_probability", "missing_answer"])
async def test_ambiguous_or_malformed_openjev_never_routes_to_rag(mutation):
    data = answers(probability=0.6 if mutation == "low_probability" else 0.94)
    if mutation == "winner_mismatch":
        data["scope"]["choice"] = "IN_GAME"
    if mutation == "invalid_probability":
        data["theme_1"]["noul"] = True
    if mutation == "missing_answer":
        data.pop("intent")
    engine = OpenJevGateway(configuration())
    await mock_http(engine, lambda req: httpx.Response(200, json={"answers": data}))
    try:
        result = await engine.route(request())
        assert result.needs_review and result.rag_candidate is None
    finally:
        await engine.close()


@pytest.mark.parametrize("role", ["correction", "routing"])
@pytest.mark.parametrize("destination", ["public_local", "remote_without_opt_in"])
async def test_both_services_block_unauthorized_external_requests(role, destination):
    changes = {role + "_base_url": "https://8.8.8.8/v1"}
    if destination == "remote_without_opt_in":
        # Construct then change a validated setting to avoid duplicate kwargs.
        config = configuration(text_remote_enabled=True, **changes)
        setattr(config, role + "_provider", "remote")
    else:
        config = configuration(**changes)
    engine = CorrectionGateway(config) if role == "correction" else OpenJevGateway(config)
    def forbidden(req):
        raise AssertionError("Unauthorized text must not leave the host")
    await mock_http(engine, forbidden)
    try:
        result = await (engine.correct(request()) if role == "correction" else engine.route(request()))
        assert result.status == "unavailable" if role == "correction" else result.needs_review
    finally:
        await engine.close()


async def test_two_private_http_apps_authenticate_and_reject_oversized_input():
    config = configuration()
    for role, path in [("correction", "/internal/correct"), ("routing", "/internal/route")]:
        app = create_app(role, config)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.post(path, json=request().model_dump(mode="json"))).status_code == 401
            headers = {"Authorization": "Bearer " + config.service_secret}
            assert (await client.post(path, content=b"x" * 131073, headers=headers)).status_code == 413
            assert (await client.post(path, json={"text": "insuffisant"}, headers=headers)).status_code == 422
            assert (await client.get("/health/ready", headers=headers)).status_code == 503
        await app.state.gateway.close()


@pytest.mark.parametrize("failed_service", [None, "correction", "routing", "stale_correction", "mixed_route"])
async def test_split_pipeline_stages_fail_independently_and_preserve_source(failed_service):
    config = WorkerSettings(_env_file=None, app_mode="test", text_processing_mode="split", service_secret="s" * 40,
                            text_routing_themes=["combat", "magie"])
    classifier = Classifier(config)
    correction, routing = CorrectionGateway(configuration()), OpenJevGateway(configuration())
    await mock_http(correction, lambda req: httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"clean_text": "Combien de dégâts inflige ce sort ?"})}}]}))
    await mock_http(routing, lambda req: httpx.Response(200, json={"answers": answers(scope="MIXED", intent="GAME_ACTION") if failed_service == "mixed_route" else answers()}))
    seen = []
    async def respond(req):
        item = TextRequest.model_validate_json(req.content)
        seen.append((req.url.path, item.text, item.remote_opt_in))
        assert req.headers["Authorization"] == "Bearer " + config.service_secret
        if (failed_service == "correction" and req.url.path.endswith("correct")) or (failed_service == "routing" and req.url.path.endswith("route")):
            return httpx.Response(503)
        if req.url.path.endswith("correct"):
            result = await correction.correct(item)
            if failed_service == "stale_correction":
                result = CorrectionResult(**{**result.model_dump(), "source": {**item.source.model_dump(), "source_revision": 2}})
        else:
            result = await routing.route(item)
        return httpx.Response(200, json=result.model_dump(mode="json"))
    await mock_http(classifier.text_services, respond)
    item = request()
    try:
        result = await classifier.classify(item.raw_text, [], remote_opt_in=True, context=item.source.model_dump(mode="json"))
        assert len(seen) == 2 and all(not remote for _, _, remote in seen)
        if failed_service in {"correction", "stale_correction"}:
            assert result.clean_text == item.raw_text and result.category == "RULES_MECHANICS"
            assert result.routing.rag_candidate.query == item.raw_text
        elif failed_service == "routing":
            assert result.clean_text.endswith("?") and result.category == "UNKNOWN"
            assert result.routing is None
        elif failed_service == "mixed_route":
            assert result.category == "UNKNOWN" and result.needs_review and result.category_confidence == 0
            assert result.routing.intent.label == "GAME_ACTION" and result.routing.status == "accepted"
            assert classifier.health()["services"]["routing"]["available"]
        else:
            assert result.clean_text.endswith("?") and result.category == "RULES_MECHANICS"
            assert result.routing.rag_candidate.query == result.clean_text
    finally:
        await classifier.close()
        await correction.close()
        await routing.close()


async def test_routing_provenance_survives_ledger_history_and_export_without_overriding_human_edit(client, app):
    _, session_id = await lobby(client)
    await prepare(client, session_id)
    await client.post(f"/api/v1/sessions/{session_id}/start")
    item = request().model_copy(update={"source": request().source.model_copy(update={"session_id": UUID(session_id)})})
    engine = OpenJevGateway(configuration())
    await mock_http(engine, lambda req: httpx.Response(200, json={"answers": answers()}))
    try:
        decision = await engine.route(item)
    finally:
        await engine.close()
    utterance_id = str(item.source.utterance_id)
    payload = {"session_id": session_id, "utterance_id": utterance_id, "start_ms": 0, "end_ms": 1000,
               "text": item.raw_text, "event_type": "utterance.final", "revision": 3,
               "idempotency_key": "two-services-final-event"}
    headers = {"Authorization": "Bearer " + app.state.config.service_secret}
    assert (await client.post("/internal/worker-events", json=payload, headers=headers)).status_code == 200
    result = Interpretation(clean_text=item.text, category="RULES_MECHANICS", routing=decision)
    payload.update(event_type="utterance.classification", revision=4, idempotency_key="two-services-routing-event",
                   interpretation=result.model_dump(mode="json"), model_id="openjev")
    assert (await client.post("/internal/worker-events", json=payload, headers=headers)).status_code == 200
    revisions = (await client.get(f"/api/v1/sessions/{session_id}/utterances/{utterance_id}/revisions")).json()
    recorded = revisions[-1]["metadata"]["interpretation"]["routing"]
    assert recorded["source"]["source_revision"] == 3
    assert recorded["rag_candidate"]["target"] == "rules"
    exported = (await client.get(f"/api/v1/sessions/{session_id}/export")).json()
    event = next(event for event in exported["events"] if event["event_type"] == "utterance.classification")
    assert event["payload"]["interpretation"]["routing"] == recorded
    row = (await client.get(f"/api/v1/sessions/{session_id}/snapshot")).json()["utterances"][0]
    assert (await client.patch(f"/api/v1/sessions/{session_id}/utterances/{utterance_id}", json={
        "expected_revision": row["revision"], "text": "Correction humaine", "category": "OUT_OF_CHARACTER",
    })).status_code == 200
    payload.update(revision=5, idempotency_key="two-services-late-routing-event")
    assert (await client.post("/internal/worker-events", json=payload, headers=headers)).status_code == 200
    current = (await client.get(f"/api/v1/sessions/{session_id}/snapshot")).json()["utterances"][0]
    assert current["text"] == "Correction humaine" and current["category"] == "OUT_OF_CHARACTER"
    events = (await client.get(f"/api/v1/sessions/{session_id}/events")).json()
    assert events[-1]["payload"]["automatic_update_applied"] is False
