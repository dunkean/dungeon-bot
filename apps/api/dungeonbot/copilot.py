"""GM assistant plugin: private inference-free preparation and explicit publication."""
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from dungeonbot_knowledge import copilot as engine
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import Field, model_validator
from sqlalchemy import delete, func, select, update

from . import models as m
from .assistant_data import allowed_utterance, material, memories, memory_json, validated_sources
from .builtin_plugins import registry_for
from .domain import lock_session, session_access
from .routes import DB, Actor
from .schemas import Input

router = APIRouter(prefix="/api/v1/sessions/{session_id}/copilot")


@router.get("/utterances/{utterance_id}/audio")
async def replay(session_id: UUID, utterance_id: UUID, request: Request, db: DB, actor: Actor):
    session, participant, manager = await session_access(db, str(session_id), actor)
    if not manager and not (participant and participant.is_player):
        raise HTTPException(403, "Rôle joueur ou MD requis")
    await lock_session(db, session.id)
    row = await db.get(m.Utterance, str(utterance_id), populate_existing=True)
    if not session.settings_json.get("retain_audio") or not row or row.session_id != session.id or not await allowed_utterance(db, row):
        raise HTTPException(404, "Extrait indisponible ou consentement retiré")
    source = await db.scalar(select(m.UtteranceSource).where(m.UtteranceSource.utterance_id == row.id)
        .order_by(m.UtteranceSource.is_primary.desc(), m.UtteranceSource.id).limit(1))
    if not source or not 0 < source.source_end_sample - source.source_start_sample <= 1_000_000:
        raise HTTPException(404, "Aucun extrait conservé pour ce passage")
    chunks = (await db.scalars(select(m.RetainedAudio).where(m.RetainedAudio.session_id == session.id,
        m.RetainedAudio.device_id == source.stream_id, m.RetainedAudio.retention_until > m.now(),
        m.RetainedAudio.start_sample < source.source_end_sample,
        m.RetainedAudio.end_sample > source.source_start_sample).order_by(m.RetainedAudio.start_sample).limit(100))).all()
    from .routes import cipher

    output = bytearray()
    cursor = source.source_start_sample
    for chunk in chunks:
        if chunk.start_sample > cursor:
            break
        end = min(chunk.end_sample, source.source_end_sample)
        if end <= cursor:
            continue
        pcm = cipher(request).decrypt(chunk.audio_ciphertext)
        if len(pcm) != (chunk.end_sample - chunk.start_sample) * 2:
            raise HTTPException(409, "Extrait incomplet")
        output.extend(pcm[(cursor-chunk.start_sample)*2:(end-chunk.start_sample)*2])
        cursor = end
        if cursor == source.source_end_sample:
            break
    if cursor != source.source_end_sample:
        output.clear()
        raise HTTPException(404, "L’extrait audio a expiré ou contient une interruption")
    return Response(bytes(output), media_type="application/octet-stream", headers={
        "Cache-Control": "no-store", "X-Audio-Format": "pcm16le;rate=16000;channels=1"})


class Source(Input):
    kind: Literal["utterance", "document", "memory"]
    id: UUID
    revision: str = Field(min_length=1, max_length=64)
    line_start: int | None = Field(default=None, ge=1)
    line_end: int | None = Field(default=None, ge=1)


class MemoryContent(Input):
    title: str = Field(min_length=1, max_length=160)
    body: str = Field(min_length=1, max_length=6000)
    kind: Literal["fact", "npc", "place", "object", "promise", "decision", "thread", "lexicon"] = "fact"
    status: Literal["rumor", "confirmed", "rejected"] = "rumor"
    visibility: Literal["gm", "table", "selected"] = "gm"
    recipient_ids: list[UUID] = Field(default_factory=list, max_length=40)
    aliases: list[str] = Field(default_factory=list, max_length=12)
    sources: list[Source] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def coherent(self):
        if (self.visibility == "selected") != bool(self.recipient_ids):
            raise ValueError("Choisissez des destinataires uniquement pour un partage ciblé")
        self.aliases = list(dict.fromkeys(a.strip() for a in self.aliases))
        if any(not 3 <= len(a) <= 100 for a in self.aliases):
            raise ValueError("Chaque alias doit contenir 3 à 100 caractères")
        if self.aliases and self.kind != "lexicon":
            raise ValueError("Les alias appartiennent au lexique")
        if self.kind == "lexicon" and self.sources:
            raise ValueError("Le lexique est saisi et vérifié manuellement")
        return self


class MemoryCreate(MemoryContent):
    client_id: UUID


class MemoryEdit(MemoryContent):
    expected_version: int = Field(ge=1)


class Preview(Input):
    person_id: UUID
    memory: MemoryContent


class Preferences(Input):
    expected_version: int = Field(ge=1)
    quiet: bool | None = None
    discovered: list[str] | None = Field(default=None, max_length=500)


class SuggestionDecision(Input):
    expected_version: int = Field(ge=1)
    action: Literal["accept", "dismiss", "later"]


class Question(Input):
    intent: Literal["retrieve", "prepare", "improvise"]
    question: str = Field(default="", max_length=2000)


class ApprovedNote(Input):
    id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=160)
    body: str = Field(min_length=1, max_length=6000)


class RecapApproval(Input):
    expected_version: int = Field(ge=1)
    notes: list[ApprovedNote] = Field(default_factory=list, max_length=12)


def references(data):
    return [ref.model_dump(mode="json", exclude_none=True) for ref in data.sources]


async def private_context(db, session, actor, question=""):
    if not registry_for(db).enabled("scenario", session.settings_json):
        return {"scenario": None}
    from .scenarios import context
    return await context(db, session.id, actor, question)


async def state_for(db, session_id):
    state = await db.get(m.AssistantState, session_id, populate_existing=True)
    if not state:
        state = m.AssistantState(session_id=session_id)
        db.add(state)
        await db.flush()
    return state


async def targets(db, session_id, ids):
    people = list((await db.scalars(select(m.SessionParticipant.person_id).where(
        m.SessionParticipant.session_id == session_id, m.SessionParticipant.is_player.is_(True),
        m.SessionParticipant.left_at.is_(None)))).all())
    if not set(map(str, ids)) <= set(people):
        raise HTTPException(422, "Destinataire absent de la table ou sans rôle joueur")
    return people


async def validate_memory(db, session, data, replacing=None):
    await targets(db, session.id, data.recipient_ids)
    await validated_sources(db, session.campaign_id, references(data))
    if any(str(ref.id) == replacing for ref in data.sources):
        raise HTTPException(422, "Une note ne peut pas être sa propre source")
    # Do not build recursive memory graphs. One level is enough for provenance.
    for ref in data.sources:
        if ref.kind == "memory":
            parent = await db.get(m.CampaignMemory, str(ref.id))
            if any(s["kind"] == "memory" for s in parent.sources_json):
                raise HTTPException(422, "Citez directement la source documentaire ou la réplique d’origine")
    if data.kind == "lexicon" and data.status == "confirmed" and data.visibility == "table":
        # Serialize aliases across sessions of the same campaign, without changing campaign data.
        await db.execute(update(m.Campaign).where(m.Campaign.id == session.campaign_id)
            .values(updated_at=m.Campaign.updated_at))
        rows = (await db.scalars(select(m.CampaignMemory).where(m.CampaignMemory.campaign_id == session.campaign_id,
            m.CampaignMemory.kind == "lexicon", m.CampaignMemory.visibility == "table",
            m.CampaignMemory.status == "confirmed"))).all()
        others = [{"title": r.title, "aliases": r.aliases_json} for r in rows if r.id != replacing]
        try:
            engine.apply_lexicon("", [*others, {"title": data.title, "aliases": data.aliases}])
        except ValueError as error:
            raise HTTPException(409, str(error)) from None


async def write_memory(db, session, actor, data, row=None):
    await validate_memory(db, session, data, row.id if row else None)
    if row is None:
        row = m.CampaignMemory(campaign_id=session.campaign_id, source_session_id=session.id,
            author_person_id=actor.person.id, client_id=str(data.client_id))
        db.add(row)
    else:
        row.version += 1
    for key in ("title", "body", "kind", "status", "visibility"):
        setattr(row, key, getattr(data, key))
    row.aliases_json, row.sources_json = data.aliases, references(data)
    await db.flush()
    await db.execute(delete(m.MemoryRecipient).where(m.MemoryRecipient.memory_id == row.id))
    db.add_all([m.MemoryRecipient(memory_id=row.id, person_id=str(pid)) for pid in set(data.recipient_ids)])
    await db.flush()
    return row


@router.get("/memories")
async def list_memories(session_id: UUID, db: DB, actor: Actor, q: str = Query("", max_length=200)):
    session, participant, manager = await session_access(db, str(session_id), actor)
    if not manager and not (participant and participant.is_player):
        raise HTTPException(403, "Rôle joueur ou MD requis")
    return {"items": await memories(db, session.campaign_id, person_id=actor.person.id, manager=manager, search=q), "limit": 200}


@router.post("/memories", status_code=201)
async def create_memory(session_id: UUID, data: MemoryCreate, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, manage=True)
    await lock_session(db, session.id)
    await db.execute(update(m.Campaign).where(m.Campaign.id == session.campaign_id).values(updated_at=m.Campaign.updated_at))
    old = await db.scalar(select(m.CampaignMemory).where(m.CampaignMemory.campaign_id == session.campaign_id,
        m.CampaignMemory.author_person_id == actor.person.id, m.CampaignMemory.client_id == str(data.client_id)))
    if old:
        view = await memory_json(db, old, True)
        if (any(getattr(old, key) != getattr(data, key) for key in ("title", "body", "kind", "status", "visibility"))
            or old.aliases_json != data.aliases or old.sources_json != references(data)
            or set(view.get("recipient_ids", [])) != set(map(str, data.recipient_ids))):
            raise HTTPException(409, "Identifiant déjà utilisé pour une autre note")
        return view
    if (await db.scalar(select(func.count()).select_from(m.CampaignMemory).where(m.CampaignMemory.campaign_id == session.campaign_id)) or 0) >= 1000:
        raise HTTPException(409, "Limite de 1 000 notes par campagne")
    row = await write_memory(db, session, actor, data)
    await db.commit()
    return await memory_json(db, row, True)


@router.patch("/memories/{memory_id}")
async def edit_memory(session_id: UUID, memory_id: UUID, data: MemoryEdit, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, manage=True)
    await lock_session(db, session.id)
    row = await db.get(m.CampaignMemory, str(memory_id), populate_existing=True)
    if not row or row.campaign_id != session.campaign_id:
        raise HTTPException(404, "Note introuvable")
    # Atomic lease also covers edits from another session in the same campaign.
    changed = await db.execute(update(m.CampaignMemory).where(m.CampaignMemory.id == row.id,
        m.CampaignMemory.version == data.expected_version).values(updated_at=m.CampaignMemory.updated_at).returning(m.CampaignMemory.id))
    if not changed.scalar_one_or_none():
        raise HTTPException(409, "La note a changé ; actualisez")
    await db.refresh(row)
    await write_memory(db, session, actor, data, row)
    await db.commit()
    return await memory_json(db, row, True)


@router.delete("/memories/{memory_id}", status_code=204)
async def delete_memory(session_id: UUID, memory_id: UUID, expected_version: int, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, manage=True)
    row = await db.get(m.CampaignMemory, str(memory_id))
    if not row or row.campaign_id != session.campaign_id:
        raise HTTPException(404, "Note introuvable")
    result = await db.execute(delete(m.CampaignMemory).where(m.CampaignMemory.id == row.id,
        m.CampaignMemory.version == expected_version).returning(m.CampaignMemory.id))
    if not result.scalar_one_or_none():
        raise HTTPException(409, "La note a changé ; actualisez")
    await db.commit()


@router.post("/preview")
async def preview(session_id: UUID, data: Preview, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, manage=True)
    await targets(db, session.id, [data.person_id])
    await validate_memory(db, session, data.memory)
    visible = data.memory.status != "rejected" and (data.memory.visibility == "table" or
        data.memory.visibility == "selected" and data.person_id in data.memory.recipient_ids)
    return {"visible": visible, "person_id": str(data.person_id), "item": {
        "title": data.memory.title, "body": data.memory.body, "kind": data.memory.kind,
        "status": data.memory.status, "sources": []} if visible else None,
        "note": "Aucune publication. Les extraits privés des sources ne sont pas montrés aux joueurs."}


@router.get("")
async def dashboard(session_id: UUID, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, manage=True)
    await lock_session(db, session.id)
    state = await state_for(db, session.id)
    context = await private_context(db, session, actor)
    rows = await material(db, session.id)
    notes = [n for n in await memories(db, session.campaign_id, manager=True) if not n["stale"]]
    briefs = engine.scene_brief(context.get("current_scene"), state.discovered_json)
    suggestions = engine.suggestions(context, rows, notes)
    current = datetime.now(UTC).timestamp()
    for suggestion in suggestions:
        saved = state.decisions_json.get(suggestion["id"], {})
        suggestion["decision"] = saved.get("action", "pending")
        if saved.get("action") == "later" and saved.get("until", 0) <= current:
            suggestion["decision"] = "pending"
    suggestions = [s for s in suggestions if s["decision"] not in {"dismiss", "later"}]
    if state.quiet:
        suggestions = []
    recap = state.recap_json
    if recap:
        try:
            await validated_sources(db, session.campaign_id, recap.get("sources", []))
        except HTTPException:
            recap = {"stale": True, "status": "stale"}
    await db.commit()
    return {"version": state.version, "quiet": state.quiet, "brief": briefs,
        "scene": context.get("current_scene"), "scene_origin": context.get("scene_origin", "unknown"),
        "upcoming": context.get("upcoming", [])[:6], "suggestions": suggestions,
        "recap": recap, "recap_version": state.recap_version,
        "method": "local_extractive", "transcript_count": len(rows)}


@router.patch("/preferences")
async def preferences(session_id: UUID, data: Preferences, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, manage=True)
    await lock_session(db, session.id)
    state = await state_for(db, session.id)
    if state.version != data.expected_version:
        raise HTTPException(409, "L’assistant a changé ; actualisez")
    if data.quiet is not None:
        state.quiet = data.quiet
    if data.discovered is not None:
        context = await private_context(db, session, actor)
        valid = {clue["id"] for clue in engine.scene_brief(context.get("current_scene"))["clues"]}
        if not set(data.discovered) <= valid:
            raise HTTPException(422, "Indice absent de la scène actuelle")
        # Retain discovery from previous scenes, while replacing the current scene's choices.
        state.discovered_json = list((set(state.discovered_json) - valid) | set(data.discovered))[-500:]
    state.version += 1
    await db.commit()
    return {"version": state.version}


@router.post("/suggestions/{suggestion_id}")
async def decide(session_id: UUID, suggestion_id: str, data: SuggestionDecision, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, manage=True)
    await lock_session(db, session.id)
    state = await state_for(db, session.id)
    if state.version != data.expected_version:
        raise HTTPException(409, "L’assistant a changé ; actualisez")
    context = await private_context(db, session, actor)
    available = engine.suggestions(context, await material(db, session.id),
        [n for n in await memories(db, session.campaign_id, manager=True) if not n["stale"]])
    if suggestion_id not in {s["id"] for s in available}:
        raise HTTPException(409, "Suggestion dépassée ; actualisez")
    current = datetime.now(UTC)
    saved = {key: value for key, value in state.decisions_json.items() if value.get("at", 0) > (current - timedelta(days=2)).timestamp()}
    saved[suggestion_id] = {"action": data.action, "at": current.timestamp(), "until": (current + timedelta(minutes=10)).timestamp()}
    state.decisions_json = dict(list(saved.items())[-300:])
    state.version += 1
    await db.commit()
    return {"version": state.version, "note": "Aucun fait de campagne ni changement de scène automatique."}


@router.post("/help")
async def help_now(session_id: UUID, data: Question, request: Request, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, manage=True)
    request.app.state.limiter.check(f"copilot:{actor.person.id}", 30, 60)
    context = await private_context(db, session, actor, data.question)
    return engine.help_now(data.intent, data.question, context, await material(db, session.id),
        [n for n in await memories(db, session.campaign_id, manager=True, search=data.question) if not n["stale"]])


@router.post("/recap")
async def generate_recap(session_id: UUID, request: Request, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, manage=True)
    request.app.state.limiter.check(f"recap:{actor.person.id}", 10, 60)
    await lock_session(db, session.id)
    state = await state_for(db, session.id)
    context = await private_context(db, session, actor)
    rows = await material(db, session.id, 1000)
    draft = engine.recap(rows, context)
    refs = [ref for item in [*draft["summary"], *draft["proposals"]] for ref in item["sources"]]
    # Keep documentary preparation bound to its current document revision too.
    for item in draft["next"]:
        source = item["source"]
        refs.append({"kind": "document", "id": source["document_id"], "revision": source["revision"],
                     "line_start": source["line_start"], "line_end": source["line_end"]})
    await validated_sources(db, session.campaign_id, refs)
    total = await db.scalar(select(func.count()).select_from(m.Utterance).where(m.Utterance.session_id == session.id,
        m.Utterance.status != "PARTIAL", m.Utterance.superseded_by.is_(None))) or 0
    draft.update(status="draft", sources=refs, coverage={"included": len(rows), "total": total, "partial": len(rows) < total})
    state.recap_json = draft
    state.recap_version += 1
    state.version += 1
    await db.commit()
    return {"recap": draft, "recap_version": state.recap_version}


@router.post("/recap/approve")
async def approve_recap(session_id: UUID, data: RecapApproval, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, manage=True)
    await lock_session(db, session.id)
    state = await state_for(db, session.id)
    if state.recap_version != data.expected_version or not state.recap_json or state.recap_json.get("status") != "draft":
        raise HTTPException(409, "Bilan absent, déjà validé ou modifié ; actualisez")
    draft = state.recap_json
    await validated_sources(db, session.campaign_id, draft["sources"])
    proposals = {p["id"]: p for p in draft["proposals"]}
    if len({n.id for n in data.notes}) != len(data.notes) or not {n.id for n in data.notes} <= proposals.keys():
        raise HTTPException(422, "Sélection de bilan invalide")
    await db.execute(update(m.Campaign).where(m.Campaign.id == session.campaign_id)
        .values(updated_at=m.Campaign.updated_at))
    count = await db.scalar(select(func.count()).select_from(m.CampaignMemory).where(m.CampaignMemory.campaign_id == session.campaign_id)) or 0
    if count + len(data.notes) > 1000:
        raise HTTPException(409, "Limite de 1 000 notes par campagne")
    created = []
    for note in data.notes:
        proposal = proposals[note.id]
        payload = MemoryCreate(title=note.title, body=note.body, kind=proposal["kind"], status="confirmed",
            visibility="gm", sources=proposal["sources"], client_id=uuid5(NAMESPACE_URL, f"{session.id}:{state.recap_version}:{note.id}"))
        row = await write_memory(db, session, actor, payload)
        created.append(row.id)
    state.recap_json = {**draft, "status": "approved", "memory_ids": created,
                       "approved_at": datetime.now(UTC).isoformat()}
    state.recap_version += 1
    state.version += 1
    await db.commit()
    return {"memory_ids": created, "recap_version": state.recap_version}
