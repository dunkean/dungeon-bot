import asyncio
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from conftest import Browser, lobby, prepare, register
from dungeonbot import models as m
from dungeonbot.knowledge import catalog, claim_job, enqueue, process_job
from dungeonbot_contracts.knowledge import Citation, KnowledgeRequest
from dungeonbot_knowledge import Catalog, QuestionRouter
from dungeonbot_worker.classification import Classifier
from dungeonbot_worker.config import WorkerSettings
from dungeonbot_worker.knowledge import answer_knowledge

BASE = "dnd5e-srd-2024"
LEGACY_BASE = "dnd5e-srd-2014"


@pytest.fixture
def auto_knowledge(monkeypatch):
    monkeypatch.setenv("DUNGEONBOT_AUTO_KNOWLEDGE", "1")


def request_for(question="Comment fonctionne la concentration ?", agent="rules"):
    base = catalog().get(BASE)
    hits = catalog().search(BASE, question, agent=agent)
    citations = [Citation.model_validate({k: v for k, v in hit.items() if k not in {"score", "record_id"}}) for hit in hits]
    return KnowledgeRequest(question=question, agent=agent, base_id=BASE, revision=base["revision"], citations=citations)


def test_vendored_srd_hashes_multilingual_retrieval_and_edition():
    store = Catalog()
    manifest = store.get(LEGACY_BASE)
    assert manifest["revision"] == "a6212beb4b278917c2cff41c2b04c4ef4f3e0d6f"
    assert sum(file["records"] for file in manifest["files"]) == 3938
    assert set(file["language"] for file in manifest["files"]) == {"en", "fr"}
    for file in manifest["files"]:
        assert hashlib.sha256((store.root / LEGACY_BASE / file["path"]).read_bytes()).hexdigest() == file["sha256"]
    examples = [
        ("Combien de dégâts inflige boule de feu ?", "fireball"),
        ("Comment fonctionne la concentration ?", "casting-a-spell"),
        ("Que fait la condition aveuglé ?", "blinded"),
        ("How does advantage and disadvantage work?", "advantage-and-disadvantage"),
    ]
    for question, expected in examples:
        hits = store.search(LEGACY_BASE, question)
        assert hits and hits[0]["record_id"] == expected, (question, [(h["title"], h["record_id"]) for h in hits])
        store.validate_citations(LEGACY_BASE, manifest["revision"], [{k: v for k, v in h.items() if k not in {"score", "record_id"}} for h in hits])
    assert store.search(LEGACY_BASE, "Qui est Elminster ?", agent="lore") == []
    assert store.search(LEGACY_BASE, "Combien de dégâts inflige le sort zyxquux inédit ?") == []


def test_registry_accepts_another_system_without_dd_enum_or_network(tmp_path):
    directory = tmp_path / "fictional-rpg"
    directory.mkdir()
    content = json.dumps([{"index": "stress", "name": "Stress", "desc": ["Le stress augmente de 1 après un échec."]}]).encode()
    (directory / "rules.json").write_bytes(content)
    manifest = {"schema_version": 1, "id": "fictional-rpg", "name": "Jeu fictif", "system": "fictional", "edition": "1",
        "revision": "snapshot-1", "languages": ["fr"], "repository": "https://example.org", "content_license": "test",
        "attribution": "Test author", "files": [{"path": "rules.json", "url": "https://example.org/rules", "category": "rules",
        "language": "fr", "records": 1, "sha256": hashlib.sha256(content).hexdigest()}]}
    (directory / "manifest.json").write_text(json.dumps(manifest))
    store = Catalog(tmp_path)
    assert store.search("fictional-rpg", "Comment fonctionne le stress ?")[0]["record_id"] == "stress"
    (directory / "rules.json").write_text("[]")
    with pytest.raises(ValueError, match="checksum"):
        Catalog(tmp_path).index("fictional-rpg")


def test_conservative_question_routing_parallel_agents():
    assert QuestionRouter.route("Je me déplace vers la porte.") == []
    assert QuestionRouter.route("Comment fonctionne la concentration ?") == ["rules"]
    assert QuestionRouter.route("Qui est Elminster ?") == ["lore"]
    assert QuestionRouter.route("Décris ce dragon et ses dégâts, quelle est son histoire ?") == ["rules", "lore"]


async def test_fused_source_removes_an_already_published_answer(app, client, auto_knowledge):
    _, session_id = await lobby(client)
    await prepare(client, session_id)
    await client.post(f"/api/v1/sessions/{session_id}/start")
    async with app.state.db.sessions() as db:
        session = await db.get(m.Session, session_id)
        source = m.Utterance(session_id=session_id, start_ms=0, end_ms=100, status="FINAL_ASR", text="Comment fonctionne la concentration ?")
        replacement = m.Utterance(session_id=session_id, start_ms=0, end_ms=100, status="FINAL_ASR", text=source.text)
        db.add_all([source, replacement])
        await db.flush()
        await enqueue(db, session, source.text, utterance=source)
        await db.commit()
        source_id, replacement_id = source.id, replacement.id
    await process_job(app, await claim_job(app))
    assert (await client.get(f"/api/v1/sessions/{session_id}/knowledge")).json()["items"][0]["status"] == "answered"
    event = {"schema_version": 1, "session_id": session_id, "event_type": "utterance.superseded", "utterance_id": source_id,
        "revision": 2, "idempotency_key": "knowledge-superseded-source", "start_ms": 0, "end_ms": 100,
        "metadata": {"superseded_by": replacement_id}}
    assert (await client.post("/internal/worker-events", json=event,
        headers={"Authorization": "Bearer " + app.state.config.service_secret})).status_code == 200
    assert not (await client.get(f"/api/v1/sessions/{session_id}/knowledge")).json()["items"]


async def test_lobby_database_selection_frozen_and_only_creator_can_start(app, client):
    campaign_id, session_id = await lobby(client)
    state = (await client.get(f"/api/v1/sessions/{session_id}")).json()
    assert state["knowledge_base_id"] == BASE
    assert state["knowledge_revision"] == catalog().get(BASE)["revision"]
    assert (await client.get("/api/v1/knowledge/bases")).json()[0]["id"] == BASE
    assert (await client.post(f"/api/v1/campaigns/{campaign_id}/sessions", json={"title": "Bad", "knowledge_base_id": "other"})).status_code == 422
    assert (await client.patch(f"/api/v1/sessions/{session_id}", json={"knowledge_base_id": "other"})).status_code == 422
    # Written questions are open from the lobby (no GPU needed).
    assert (await client.post(f"/api/v1/sessions/{session_id}/knowledge/questions", json={"question": "Comment fonctionne la concentration ?"})).status_code == 202
    async with Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") as other:
        await register(other, "other@example.org", "Autre")
        await other.post(f"/api/v1/sessions/{session_id}/participants")
        assert (await other.post(f"/api/v1/sessions/{session_id}/start")).status_code in {403, 404}
    await prepare(client, session_id)
    assert (await client.post(f"/api/v1/sessions/{session_id}/start")).status_code == 200
    assert (await client.patch(f"/api/v1/sessions/{session_id}", json={"knowledge_base_id": BASE})).status_code == 409


async def test_manual_rules_and_missing_lore_persist_real_citations(app, client):
    _, session_id = await lobby(client)
    await prepare(client, session_id)
    await client.post(f"/api/v1/sessions/{session_id}/start")
    for question in ["Comment fonctionne la concentration ?", "Qui est Elminster ?"]:
        response = await client.post(f"/api/v1/sessions/{session_id}/knowledge/questions", json={"question": question})
        assert response.status_code == 202
    while identifier := await claim_job(app):
        await process_job(app, identifier)
    data = (await client.get(f"/api/v1/sessions/{session_id}/knowledge")).json()
    found = next(item for item in data["items"] if item["agent"] == "rules")
    assert found["status"] == "answered" and found["result"]["method"] == "extractive"
    assert "concentration" in found["result"]["answer"].lower()
    assert found["result"]["citations"][0]["base_id"] == BASE
    assert next(item for item in data["items"] if item["agent"] == "lore")["status"] == "no_match"
    async with Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") as stranger:
        assert (await stranger.get(f"/api/v1/sessions/{session_id}/knowledge")).status_code == 401


async def test_legacy_lobby_keeps_its_edition_and_agents_after_default_upgrade(app, client):
    campaign_id, current_id = await lobby(client)
    created = await client.post(f"/api/v1/campaigns/{campaign_id}/sessions",
        json={"title": "Table 2014 conservée", "knowledge_base_id": LEGACY_BASE})
    assert created.status_code == 201
    legacy_id = created.json()["id"]
    revision = catalog().get(LEGACY_BASE)["revision"]
    assert created.json()["knowledge_revision"] == revision
    assert (await client.get(f"/api/v1/sessions/{current_id}")).json()["knowledge_base_id"] == BASE
    await prepare(client, legacy_id)
    assert (await client.post(f"/api/v1/sessions/{legacy_id}/start")).status_code == 200
    assert (await client.patch(f"/api/v1/sessions/{legacy_id}", json={"knowledge_base_id": BASE})).status_code == 409
    await client.post(f"/api/v1/sessions/{legacy_id}/knowledge/questions",
        json={"question": "Comment fonctionne la concentration ?"})
    while identifier := await claim_job(app):
        await process_job(app, identifier)
    state = (await client.get(f"/api/v1/sessions/{legacy_id}")).json()
    assert (state["knowledge_base_id"], state["knowledge_revision"]) == (LEGACY_BASE, revision)
    answer = (await client.get(f"/api/v1/sessions/{legacy_id}/knowledge")).json()["items"][0]
    assert answer["status"] == "answered"
    assert all(citation["base_id"] == LEGACY_BASE and citation["revision"] == revision
               for citation in answer["result"]["citations"])


async def test_final_transcript_enqueues_agents_without_blocking_audio_and_deduplicates(app, client, auto_knowledge):
    _, session_id = await lobby(client)
    device = await prepare(client, session_id)
    await client.post(f"/api/v1/sessions/{session_id}/start")
    utterance_id = str(uuid4())
    event = {"schema_version": 1, "session_id": session_id, "event_type": "utterance.final", "utterance_id": utterance_id,
        "revision": 1, "idempotency_key": "auto-rules-final-1", "start_ms": 0, "end_ms": 1000,
        "text": "Comment fonctionne la concentration ?", "model_id": "test-ASR",
        "sources": [{"stream_id": device, "local_speaker_id": "0", "source_start_sample": 0, "source_end_sample": 16000}]}
    response = await client.post("/internal/worker-events", json=event, headers={"Authorization": "Bearer " + app.state.config.service_secret})
    assert response.status_code == 200
    await client.post("/internal/worker-events", json=event, headers={"Authorization": "Bearer " + app.state.config.service_secret})
    assert len((await client.get(f"/api/v1/sessions/{session_id}/knowledge")).json()["items"]) == 1
    started, release = asyncio.Event(), asyncio.Event()
    original = app.state.gpu.knowledge
    async def blocked(data):
        started.set()
        await release.wait()
        return await original(data)
    app.state.gpu.knowledge = blocked
    identifier = await claim_job(app)
    working = asyncio.create_task(process_job(app, identifier))
    await asyncio.wait_for(started.wait(), 3)
    try:
        # A second ASR event commits while generation is blocked.
        next_event = {**event, "utterance_id": str(uuid4()), "idempotency_key": "parallel-ASR-event", "text": "Je tente de crocheter la porte."}
        async with asyncio.timeout(2):
            assert (await client.post("/internal/worker-events", json=next_event, headers={"Authorization": "Bearer " + app.state.config.service_secret})).status_code == 200
    finally:
        release.set()
        await working


@pytest.mark.parametrize("erase", [False, True])
async def test_changed_or_erased_source_is_not_published(app, client, erase, auto_knowledge):
    _, session_id = await lobby(client)
    await prepare(client, session_id)
    await client.post(f"/api/v1/sessions/{session_id}/start")
    async with app.state.db.sessions() as db:
        session = await db.get(m.Session, session_id)
        utterance = m.Utterance(session_id=session_id, start_ms=0, end_ms=100, status="FINAL_ASR", text="Comment fonctionne la concentration ?")
        db.add(utterance)
        await db.flush()
        jobs = await enqueue(db, session, utterance.text, utterance=utterance)
        await db.commit()
        identifier = jobs[0].id
        utterance_id = utterance.id
    identifier = await claim_job(app)
    original = app.state.gpu.knowledge
    async def changed(data):
        async with app.state.db.sessions() as db:
            utterance = await db.get(m.Utterance, utterance_id)
            if erase:
                await db.delete(utterance)
            else:
                utterance.text = "Je ferme la porte."
            await db.commit()
        return await original(data)
    app.state.gpu.knowledge = changed
    await process_job(app, identifier)
    assert not (await client.get(f"/api/v1/sessions/{session_id}/knowledge")).json()["items"]
    events = (await client.get(f"/api/v1/sessions/{session_id}/events")).json()
    assert not any(event["event_type"] == "knowledge.answer" for event in events)


async def test_local_knowledge_generator_rejects_invented_sources_and_remote_destination():
    config = WorkerSettings(_env_file=None, app_mode="test", asr_backend="faster_whisper", llm_provider="local")
    classifier = Classifier(config)
    await classifier.http.aclose()
    classifier.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200,
        json={"choices": [{"message": {"content": json.dumps({"answer": "Invented.", "source_ids": ["missing"]})}}]})))
    engine = SimpleNamespace(config=config, classifier=classifier)
    try:
        with pytest.raises(ValueError, match="Invented citation"):
            await answer_knowledge(engine, request_for())
        config.llm_base_url = "https://8.8.8.8/v1"
        with pytest.raises(ValueError, match="Local inference"):
            await answer_knowledge(engine, request_for())
        config.asr_backend, config.app_mode = "mock", "demo"
        result = await answer_knowledge(engine, request_for())
        assert result.method == "extractive" and result.model is None
        assert "concentration" in result.answer.lower()
    finally:
        await classifier.close()


async def test_table_talk_does_not_trigger_agents_by_default(app, client, monkeypatch):
    from dungeonbot import knowledge

    monkeypatch.delenv("DUNGEONBOT_AUTO_KNOWLEDGE", raising=False)

    class Utterance:
        id, revision, superseded_by = "u", 1, None

    class Session:
        id = "s"
        knowledge_base_id = "b"
        knowledge_revision = "r"

    monkeypatch.setattr(knowledge, "knowledge_active", lambda db, session: True)

    class DB:
        async def scalars(self, *args):
            class R:
                def all(self):
                    return []
            return R()

    assert await knowledge.enqueue(DB(), Session(), "Comment fonctionne la concentration ?", utterance=Utterance()) == []
