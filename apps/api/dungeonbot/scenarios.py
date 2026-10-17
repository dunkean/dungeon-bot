"""GM-only scenario library and retrieval over the current transcript.

Private payloads never enter the shared event ledger, worker relay, or exports.
Retrieval is computed from current projections, so corrections and erasure do
not leave a durable copy of a removed utterance in a generated answer.
"""
import asyncio
from typing import Literal
from uuid import UUID

from dungeonbot_knowledge.scenario import extract_document, parse_document, retrieve
from fastapi import APIRouter, HTTPException, Request
from pydantic import Field
from sqlalchemy import delete, func, select, update

from . import models as m
from .domain import MANAGERS, campaign_access, lock_session, session_access
from .routes import DB, Actor
from .schemas import Input

router = APIRouter(prefix="/api/v1")


class ScenarioCreate(Input):
    title: str = Field(min_length=1, max_length=160)


class DocumentCreate(Input):
    filename: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=300_000)
    kind: Literal["scenario", "reference"] = "scenario"


class ScenarioSelect(Input):
    scenario_id: UUID | None


class Progress(Input):
    expected_version: int = Field(ge=1)
    current_scene_id: str | None = Field(default=None, max_length=120)
    completed: list[str] = Field(default_factory=list, max_length=2000)


class ScenarioQuestion(Input):
    question: str = Field(min_length=1, max_length=2000)


async def scenario_campaign_access(db, campaign_id, actor):
    """A delegated lobby GM can prepare the campaign without owning its lobby.

    The library is shared by the campaign's GMs. Compute capability alone never
    grants access, and current role checks also handle subsequent revocation.
    """
    if not await db.get(m.Campaign, campaign_id):
        raise HTTPException(404, "Campagne introuvable")
    try:
        await campaign_access(db, campaign_id, actor, manage=True)
        return
    except HTTPException:
        pass
    session_id = await db.scalar(select(m.Session.id).join(m.SessionParticipant,
        m.SessionParticipant.session_id == m.Session.id).where(m.Session.campaign_id == campaign_id,
        m.SessionParticipant.person_id == actor.person.id, m.SessionParticipant.left_at.is_(None),
        m.SessionParticipant.role.in_(MANAGERS)).limit(1))
    if not session_id:
        raise HTTPException(403, "Droit MD requis")
    await session_access(db, session_id, actor, manage=True)


async def scenario_access(db, identifier, actor):
    scenario = await db.get(m.Scenario, identifier)
    if not scenario:
        raise HTTPException(404, "Scénario introuvable")
    await scenario_campaign_access(db, scenario.campaign_id, actor)
    return scenario


def document_json(row):
    return {"id": row.id, "filename": row.filename, "kind": row.kind, "revision": row.revision,
            "characters": len(row.text), "scenes": len(row.index_json["scenes"])}


async def documents(db, scenario_id):
    return list((await db.scalars(select(m.ScenarioDocument).where(m.ScenarioDocument.scenario_id == scenario_id)
                                 .order_by(m.ScenarioDocument.created_at, m.ScenarioDocument.id))).all())


@router.get("/campaigns/{campaign_id}/scenarios")
async def list_scenarios(campaign_id: UUID, db: DB, actor: Actor):
    await scenario_campaign_access(db, str(campaign_id), actor)
    rows = (await db.scalars(select(m.Scenario).where(m.Scenario.campaign_id == str(campaign_id))
                             .order_by(m.Scenario.created_at, m.Scenario.id))).all()
    return {"items": [{"id": row.id, "title": row.title} for row in rows]}


@router.post("/campaigns/{campaign_id}/scenarios", status_code=201)
async def create_scenario(campaign_id: UUID, data: ScenarioCreate, db: DB, actor: Actor):
    await scenario_campaign_access(db, str(campaign_id), actor)
    count = await db.scalar(select(func.count()).select_from(m.Scenario).where(m.Scenario.campaign_id == str(campaign_id)))
    if (count or 0) >= 50:
        raise HTTPException(409, "Limite de 50 scénarios par campagne")
    row = m.Scenario(campaign_id=str(campaign_id), title=data.title)
    db.add(row)
    await db.commit()
    return {"id": row.id, "title": row.title}


@router.delete("/scenarios/{scenario_id}", status_code=204)
async def delete_scenario(scenario_id: UUID, db: DB, actor: Actor):
    await scenario_access(db, str(scenario_id), actor)
    from .assistant_data import purge_material

    await purge_material(db, document_ids=[d.id for d in await documents(db, str(scenario_id))])
    await db.execute(delete(m.Scenario).where(m.Scenario.id == str(scenario_id)))
    await db.commit()


@router.get("/scenarios/{scenario_id}/documents")
async def list_documents(scenario_id: UUID, db: DB, actor: Actor):
    await scenario_access(db, str(scenario_id), actor)
    return {"items": [document_json(row) for row in await documents(db, str(scenario_id))]}


async def store_document(db, scenario_id, filename, text, kind):
    # Serialize imports on the scenario row so quotas also hold under races.
    await db.execute(update(m.Scenario).where(m.Scenario.id == scenario_id)
                     .values(updated_at=m.Scenario.updated_at))
    existing = await documents(db, scenario_id)
    if len(existing) >= 20 or sum(len(d.text) for d in existing) + len(text) > 1_000_000:
        raise HTTPException(409, "Limite de 20 documents et 1 million de caractères par scénario")
    identifier = m.uid()
    try:
        index = await asyncio.to_thread(parse_document, identifier, filename, text)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    if kind == "reference":
        index["scenes"] = []
        for passage in index["passages"]:
            passage["scene_id"] = None
    row = m.ScenarioDocument(id=identifier, scenario_id=scenario_id, filename=filename,
                             kind=kind, text=text, revision=index["revision"], index_json=index)
    db.add(row)
    await db.commit()
    return document_json(row)


@router.post("/scenarios/{scenario_id}/documents", status_code=201)
async def add_document(scenario_id: UUID, data: DocumentCreate, request: Request, db: DB, actor: Actor):
    await scenario_access(db, str(scenario_id), actor)
    request.app.state.limiter.check(f"scenario-import:{actor.person.id}", 30, 60)
    return await store_document(db, str(scenario_id), data.filename, data.text, data.kind)


@router.post("/scenarios/{scenario_id}/upload", status_code=201)
async def upload(scenario_id: UUID, request: Request, db: DB, actor: Actor,
                 filename: str, kind: Literal["scenario", "reference"] = "scenario"):
    await scenario_access(db, str(scenario_id), actor)
    request.app.state.limiter.check(f"scenario-import:{actor.person.id}", 30, 60)
    if not filename.strip() or len(filename) > 200:
        raise HTTPException(422, "Nom de fichier invalide")
    try:
        text = await asyncio.to_thread(extract_document, filename, await request.body())
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    return await store_document(db, str(scenario_id), filename, text, kind)


@router.get("/scenarios/{scenario_id}/documents/{document_id}")
async def read_document(scenario_id: UUID, document_id: UUID, db: DB, actor: Actor):
    await scenario_access(db, str(scenario_id), actor)
    row = await db.get(m.ScenarioDocument, str(document_id))
    if not row or row.scenario_id != str(scenario_id):
        raise HTTPException(404, "Document introuvable")
    return {**document_json(row), "text": row.text}


@router.delete("/scenarios/{scenario_id}/documents/{document_id}", status_code=204)
async def delete_document(scenario_id: UUID, document_id: UUID, db: DB, actor: Actor):
    await scenario_access(db, str(scenario_id), actor)
    row = await db.get(m.ScenarioDocument, str(document_id))
    if not row or row.scenario_id != str(scenario_id):
        raise HTTPException(404, "Document introuvable")
    from .assistant_data import purge_material

    await purge_material(db, document_ids=[row.id])
    await db.delete(row)
    await db.commit()


@router.put("/sessions/{session_id}/scenario")
async def select_scenario(session_id: UUID, data: ScenarioSelect, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, manage=True)
    if data.scenario_id:
        scenario = await db.get(m.Scenario, str(data.scenario_id))
        if not scenario or scenario.campaign_id != session.campaign_id:
            raise HTTPException(404, "Scénario introuvable dans cette campagne")
    await lock_session(db, session.id)
    state = await db.get(m.SessionScenario, session.id)
    selected = str(data.scenario_id) if data.scenario_id else None
    if not state:
        db.add(m.SessionScenario(session_id=session.id, scenario_id=selected))
    elif state.scenario_id != selected:
        state.scenario_id = selected
        state.current_scene_id, state.completed_json = None, []
        state.version += 1
    await db.commit()
    return {"scenario_id": str(data.scenario_id) if data.scenario_id else None}


async def context(db, session_id, actor, question=""):
    await session_access(db, session_id, actor, manage=True)
    state = await db.get(m.SessionScenario, session_id)
    if not state or not state.scenario_id:
        return {"scenario": None}
    scenario = await db.get(m.Scenario, state.scenario_id)
    if not scenario:
        return {"scenario": None}
    docs = await documents(db, scenario.id)
    scenes = [s for d in docs for s in d.index_json["scenes"]]
    current_scene_id = state.current_scene_id if state.current_scene_id in {s["id"] for s in scenes} else None
    valid_items = {i["id"] for s in scenes for i in s["items"]}
    completed = [identifier for identifier in state.completed_json if identifier in valid_items]
    utterances = list((await db.scalars(select(m.Utterance).where(m.Utterance.session_id == session_id,
        m.Utterance.status != "PARTIAL", m.Utterance.superseded_by.is_(None))
        .order_by(m.Utterance.start_ms.desc(), m.Utterance.id).limit(12))).all())
    # Respect live consent, including the short gap before durable erasure runs.
    from .routes import check_device_consents
    allowed = []
    for utterance in reversed(utterances):
        sources = (await db.scalars(select(m.UtteranceSource).where(m.UtteranceSource.utterance_id == utterance.id))).all()
        try:
            for source in sources:
                device = await db.get(m.CaptureDevice, source.stream_id)
                if not device:
                    raise HTTPException(403)
                await check_device_consents(db, device)
        except HTTPException:
            continue
        allowed.append(utterance)
    query = "\n".join((u.text or u.raw_text)[:2000] for u in allowed)[-14000:] + "\n" + question
    result = await asyncio.to_thread(retrieve, [d.index_json for d in docs], query,
                                    current_scene_id=current_scene_id, completed=completed,
                                    scene_query="\n".join((u.text or u.raw_text)[:2000] for u in allowed[-3:]))
    # Keep response bounded even for a large section with no subheadings.
    for scene in [result["current_scene"], result["suggested_scene"]]:
        if scene:
            scene["details"] = scene["details"][:12000]
    for item in result["upcoming"]:
        item["details"] = item["details"][:6000]
    # The thread yields to concurrent correction/erasure and permission changes.
    # Discard a changed snapshot instead of releasing stale private material.
    await session_access(db, session_id, actor, manage=True)
    live_documents = (await db.execute(select(m.ScenarioDocument.id, m.ScenarioDocument.revision)
        .where(m.ScenarioDocument.scenario_id == scenario.id))).all()
    if set(live_documents) != {(d.id, d.revision) for d in docs}:
        raise HTTPException(409, "Les documents ont changé ; actualisez le suivi")
    if allowed:
        fresh = (await db.execute(select(m.Utterance.id, m.Utterance.revision, m.Utterance.text,
            m.Utterance.raw_text, m.Utterance.status, m.Utterance.superseded_by)
            .where(m.Utterance.id.in_([u.id for u in allowed])))).all()
        if set(fresh) != {(u.id, u.revision, u.text, u.raw_text, u.status, u.superseded_by) for u in allowed}:
            raise HTTPException(409, "La transcription a changé ; actualisez le suivi")
        for utterance in allowed:
            sources = (await db.scalars(select(m.UtteranceSource).where(m.UtteranceSource.utterance_id == utterance.id))).all()
            for source in sources:
                device = await db.get(m.CaptureDevice, source.stream_id, populate_existing=True)
                if not device:
                    raise HTTPException(409, "La confidentialité a changé ; actualisez le suivi")
                await check_device_consents(db, device)
    return {"scenario": {"id": scenario.id, "title": scenario.title}, "version": state.version,
            "completed": completed, "confirmed_scene_id": current_scene_id,
            "documents": [document_json(d) for d in docs],
            "transcript_sources": [{"id": u.id, "revision": u.revision} for u in allowed],
            "question": question, **result}


@router.get("/sessions/{session_id}/scenario")
async def get_context(session_id: UUID, db: DB, actor: Actor):
    return await context(db, str(session_id), actor)


@router.post("/sessions/{session_id}/scenario/questions")
async def ask_scenario(session_id: UUID, data: ScenarioQuestion, request: Request, db: DB, actor: Actor):
    await session_access(db, str(session_id), actor, manage=True)
    request.app.state.limiter.check(f"scenario-query:{actor.person.id}", 30, 60)
    return await context(db, str(session_id), actor, data.question)


@router.patch("/sessions/{session_id}/scenario/progress")
async def progress(session_id: UUID, data: Progress, db: DB, actor: Actor):
    await session_access(db, str(session_id), actor, manage=True)
    await lock_session(db, str(session_id))
    state = await db.get(m.SessionScenario, str(session_id))
    if not state or not state.scenario_id:
        raise HTTPException(409, "Choisissez un scénario")
    if state.version != data.expected_version:
        raise HTTPException(409, "Le suivi a changé ; rechargez avant de modifier")
    docs = await documents(db, state.scenario_id)
    scenes = [s for d in docs for s in d.index_json["scenes"]]
    if data.current_scene_id and data.current_scene_id not in {s["id"] for s in scenes}:
        raise HTTPException(422, "Scène inconnue")
    if not set(data.completed) <= {i["id"] for s in scenes for i in s["items"]}:
        raise HTTPException(422, "Élément de scénario inconnu")
    state.current_scene_id = data.current_scene_id
    state.completed_json = list(dict.fromkeys(data.completed))
    state.version += 1
    await db.commit()
    return {"version": state.version}
