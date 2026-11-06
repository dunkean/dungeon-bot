"""Durable, bounded knowledge agents, independent of the live audio relay."""
import asyncio
import base64
import contextlib
import logging
import os
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import lru_cache
from typing import Literal
from uuid import UUID, uuid4

import httpx
from dungeonbot_contracts.knowledge import Citation, KnowledgeAnswer, KnowledgeRequest
from dungeonbot_knowledge import QuestionRouter, fingerprint
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select, true, update

from . import cloud_agents
from . import models as m
from .builtin_plugins import catalog_for, game_catalog, knowledge_active
from .chat import person_name, post_message, run_spoken
from .consent_checks import consent_active
from .domain import (
    act_as,
    append_event,
    lock_session,
    seat_label,
    seat_mode,
    seat_people,
    session_access,
    session_tuning,
    utterance_discarded,
)
from .routes import DB, Actor, public_settings
from .security import Principal, aware, digest, now, secret
from .wake import WAKE_MAX_AGE_MS, WAKE_NAMES, failed_order, parse_follow_up, parse_wake, unparsed_roll

router = APIRouter()
log = logging.getLogger(__name__)

TRANSCRIPT_AGENT = "transcript"  # job.agent is "transcript:<lines>"
LINE_MAX_CHARS = 500
LINES_MAX_CHARS = 8000
LOCAL_READING = ("Réponds uniquement d'après les extraits, en nommant qui a dit quoi, en une à trois phrases. "
                 "S'ils ne contiennent pas la réponse, dis que tu ne sais pas et n'invente rien. Question : ")
SPOKEN_COMMANDS = {"init": "/init", "roll": "/roll", "next": "/next", "turn": "/turn"}


@lru_cache(maxsize=1)
def catalog():
    return game_catalog()


def job_json(job):
    return {"id": job.id, "session_id": job.session_id, "utterance_id": job.utterance_id,
            "person_id": job.person_id, "question": job.question, "agent": job.agent,
            "base_id": job.base_id, "base_revision": job.base_revision, "source_revision": job.source_revision,
            "status": job.status, "result": job.result_json, "failure": job.failure,
            "visibility": job.visibility, "model_tier": job.model_tier,
            "created_at": aware(job.created_at).isoformat(), "updated_at": aware(job.updated_at).isoformat()}


def wake_source(utterance_id: str) -> str:
    """source_hash of a question asked by name. Such a job stands on the raw final: it must outlive the
    curated text of its utterance, and no text can hash to this."""
    return fingerprint("wake " + utterance_id)


def asked_by_name(job) -> bool:
    return bool(job.utterance_id) and job.source_hash == wake_source(job.utterance_id)


async def enqueue(db, session, question, *, utterance=None, actor=None, private=False, tier="fast", wake=False,
                  window=None):
    """`wake`: a transcript line addressed by name, as explicit as a typed question.
    `window`: read that many transcript lines instead of the rules base."""
    if not knowledge_active(db, session) or not session.knowledge_base_id or not session.knowledge_revision:
        return []
    question = question.strip()[:2000]
    source_hash = wake_source(utterance.id) if wake else fingerprint(question)
    if utterance and not wake:
        changed = true() if utterance.superseded_by else m.KnowledgeJob.source_hash != source_hash
        stale = (await db.scalars(select(m.KnowledgeJob).where(m.KnowledgeJob.utterance_id == utterance.id,
            changed,
            m.KnowledgeJob.status != "obsolete"))).all()
        for job in stale:
            job.status, job.result_json = "obsolete", None
        if stale:
            await append_event(db, session.id, "knowledge.invalidated", {"utterance_id": utterance.id},
                               f"knowledge-invalidated:{utterance.id}:{utterance.revision}")
        if utterance.superseded_by:
            return []
    if actor is None and not wake:
        # Automatic answers to rules questions heard at the table: off unless the lobby
        # manager enables them (env override kept for tests/ops).
        auto = bool((session.settings_json or {}).get("auto_rules_questions")) if hasattr(session, "settings_json") else False
        if not auto and os.environ.get("DUNGEONBOT_AUTO_KNOWLEDGE", "0") != "1":
            return []
        if cloud_agents.enabled() and str(getattr(utterance, "category", "") or "") not in {"RULES_MECHANICS", "Category.RULES_MECHANICS"}:
            # The cloud model already sorted the line: only rules talk phrased as a question.
            return []
    agents = [f"{TRANSCRIPT_AGENT}:{window}"] if window else QuestionRouter.route(question, explicit=actor is not None or wake)
    if not agents:
        return []
    if cloud_agents.enabled():
        # One agent call searches rules and lore itself.
        agents = agents[:1]
    count = await db.scalar(select(func.count()).select_from(m.KnowledgeJob).where(
        m.KnowledgeJob.session_id == session.id, m.KnowledgeJob.status.in_(["queued", "running"])))
    global_count = await db.scalar(select(func.count()).select_from(m.KnowledgeJob).where(
        m.KnowledgeJob.status.in_(["queued", "running"])))
    if count + len(agents) > 32 or global_count + len(agents) > 256:
        if actor:
            raise HTTPException(429, "Les agents traitent déjà plusieurs questions ; réessayez bientôt")
        return []
    jobs = []
    for agent in agents:
        key = digest(f"{session.id}:{utterance.id if utterance else secret()}:{source_hash}:{session.knowledge_base_id}:{session.knowledge_revision}:{agent}:{tier}")
        if await db.scalar(select(m.KnowledgeJob.id).where(m.KnowledgeJob.dedupe_key == key)):
            continue
        job = m.KnowledgeJob(session_id=session.id, utterance_id=utterance.id if utterance else None,
            person_id=actor.person.id if actor else (utterance.person_id if utterance else None),
            auth_session_id=actor.auth.id if actor else None, dedupe_key=key,
            base_id=session.knowledge_base_id, base_revision=session.knowledge_revision,
            agent=agent, question=question, source_hash=source_hash, visibility="private" if private else "table",
            model_tier="smart" if tier == "smart" and (actor or wake) else "fast",
            source_revision=utterance.revision if utterance else None)
        db.add(job)
        await db.flush()
        if not private:
            await append_event(db, session.id, "knowledge.queued", job_json(job), "knowledge-queued:" + job.id)
        jobs.append(job)
    return jobs


def too_old(session, utterance) -> bool:
    """A spooled final delivered long after the speech is a replay. Utterances and session.started_at
    share the session timeline: the audio socket anchors on that same date."""
    if not session.started_at:
        return False
    return (now() - aware(session.started_at)).total_seconds() * 1000 - utterance.end_ms > WAKE_MAX_AGE_MS


async def follow_replacement(db, utterance):
    """Two microphones fused after the question fired: the answer follows the utterance that stays."""
    jobs = (await db.scalars(select(m.KnowledgeJob).where(m.KnowledgeJob.utterance_id == utterance.id,
        m.KnowledgeJob.source_hash == wake_source(utterance.id), m.KnowledgeJob.status != "obsolete"))).all()
    for job in jobs:
        job.utterance_id, job.source_hash = utterance.superseded_by, wake_source(utterance.superseded_by)


async def ask_by_name(db, app, session, utterance, question, window=None):
    person_id = utterance.person_id
    try:
        app.state.limiter.check(f"knowledge:{person_id or session.id}", 15, 60)
    except HTTPException:
        return
    ensure_game_base(db, session)
    tier = session_tuning(session.settings_json).rag_voice_tier
    jobs = await enqueue(db, session, question, utterance=utterance, wake=True, tier=tier, window=window)
    if jobs:
        await post_message(db, session.id, kind="rule_question", body=question[:2000], client_id=utterance.id,
                           sender_person_id=person_id,
                           sender_name=await person_name(db, session, person_id) if person_id else None,
                           data={"job_ids": [job.id for job in jobs]})


async def heard_by_name(db, session, utterance) -> bool:
    """React to a line addressed by name. The raw text decides first, because curation and the lexicon may
    rewrite the name. Whisper rarely writes the pause an address needs, so the corrected line gets a second
    look when it arrives. True when the line belongs to the assistant: the automatic answers leave it alone.

    The hook runs again on classification, correction and replacement. The `wake:` ledger key makes one
    utterance act once, across API restarts; the event carries no text.
    """
    app = db.info.get("app")
    if app is None or utterance.status == "PARTIAL":
        return False
    mark = "wake:" + utterance.id
    marked = await db.scalar(select(m.SessionEvent.id).where(m.SessionEvent.session_id == session.id,
                                                             m.SessionEvent.idempotency_key == mark))
    if utterance.superseded_by:
        if marked:
            await follow_replacement(db, utterance)
        return bool(marked)
    raw = utterance.raw_text or ""
    call = parse_wake(raw) or parse_wake(utterance.text or "")
    fresh = utterance.status == "FINAL_ASR" or (utterance.status == "INTERPRETED" and call is not None)
    if marked or not fresh or session.status != "LIVE" or too_old(session, utterance):
        return bool(marked) or call is not None or failed_order(raw)
    listener = app.state.wake
    person_id = utterance.person_id
    # Unattributed: only the microphone can tell that the second half comes from the same speaker.
    speaker = person_id or f"stream:{utterance.primary_stream_id}"
    waited = listener.take(session.id, speaker, utterance.start_ms)
    if call is None:
        call = parse_follow_up(raw) if waited else None
        if call is None:
            return failed_order(raw)
    if listener.cooling(session.id, person_id, utterance.end_ms):
        return True
    await append_event(db, session.id, "wake.heard", {"utterance_id": utterance.id}, mark)
    if call.kind == "name":
        listener.wait_for(session.id, speaker, utterance.end_ms)
        return True
    listener.fire(session.id, person_id, utterance.end_ms)
    if call.kind in {"rule", "ask"}:
        await ask_by_name(db, app, session, utterance, call.text, call.count or None)
    else:
        await run_spoken(db, app, session, person_id, False, utterance.id, call.kind, call.text)
    return True


async def on_transcript(db, session, text, *, utterance):
    """Transcript hook of the plugin: only a line addressed by name is explicit."""
    if await heard_by_name(db, session, utterance):
        return []
    return await enqueue(db, session, text, utterance=utterance)


def ensure_game_base(db, session):
    """Nobody picks a base in a table-link lobby: without one, use the default (SRD 5.2.1) rather than
    refuse the question. A lobby that chose its base keeps it."""
    if session.knowledge_base_id and session.knowledge_revision:
        return
    store = catalog_for(db)
    if store.bases:
        base = store.get(session.knowledge_base_id or store.default_id())
        session.knowledge_base_id, session.knowledge_revision = base["id"], base["revision"]


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=2000)
    # "smart" = Sonnet (better reasoning, ~5x the cost); default fast = Haiku.
    model: Literal["fast", "smart"] = "fast"


@router.get("/api/v1/knowledge/bases")
async def bases(db: DB, actor: Actor):
    return catalog_for(db).list()


@router.get("/api/v1/sessions/{session_id}/knowledge")
async def answers(session_id: UUID, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor)
    jobs = (await db.scalars(select(m.KnowledgeJob).where(m.KnowledgeJob.session_id == session.id,
        m.KnowledgeJob.visibility == "table", m.KnowledgeJob.status != "obsolete")
        .order_by(m.KnowledgeJob.created_at.desc(), m.KnowledgeJob.id).limit(50))).all()
    return {"base": next((base for base in catalog_for(db).list() if base["id"] == session.knowledge_base_id), None),
            "items": await with_askers(db, session, jobs), "last_seq": session.event_seq}


async def with_askers(db, session, jobs) -> list[dict]:
    """Jobs + who asked (seat "player (character)" on a prepared table, else the display name)."""
    seats = seat_people(session.settings_json)
    names: dict[str, str | None] = {}
    items = []
    for job in jobs:
        item = job_json(job)
        person_id = job.person_id
        if person_id and person_id not in names:
            seat = seats.get(person_id)
            person = None if seat else await db.get(m.Person, person_id)
            names[person_id] = seat_label(seat) if seat else (person.display_name if person else None)
        item["asker"] = names.get(person_id) if person_id else None
        items.append(item)
    return items


class AutoQuestions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


@router.put("/api/v1/sessions/{session_id}/knowledge/auto")
async def set_auto_questions(session_id: UUID, data: AutoQuestions, db: DB, actor: Actor):
    """Lobby manager switch, usable at any time (also during a live game)."""
    await session_access(db, str(session_id), actor, True)
    session = await lock_session(db, str(session_id))
    session.settings_json = {**session.settings_json, "auto_rules_questions": data.enabled}
    session.version += 1
    await append_event(db, session.id, "session.updated", {"id": session.id, "settings": public_settings(session.settings_json),
                       "version": session.version}, f"auto-questions:{secret()}")
    await db.commit()
    return {"auto_rules_questions": data.enabled}


@router.post("/api/v1/sessions/{session_id}/knowledge/questions", status_code=202)
async def ask(session_id: UUID, data: Question, request: Request, db: DB, actor: Actor):
    return {"items": (await submit_question(session_id, data, request, db, actor))["items"]}


@router.get("/api/v1/sessions/{session_id}/knowledge/private-questions")
async def private_answers(session_id: UUID, db: DB, actor: Actor, as_person: UUID | None = None):
    actor = await act_as(db, actor, session_id, as_person)
    session, _, manager = await session_access(db, str(session_id), actor)
    condition = [m.KnowledgeJob.session_id == session.id, m.KnowledgeJob.visibility == "private"]
    if not manager:
        condition.append(m.KnowledgeJob.person_id == actor.person.id)
    jobs = (await db.scalars(select(m.KnowledgeJob).where(*condition)
        .order_by(m.KnowledgeJob.created_at.desc(), m.KnowledgeJob.id).limit(50))).all()
    return {"items": await with_askers(db, session, jobs)}


@router.post("/api/v1/sessions/{session_id}/knowledge/private-questions", status_code=202)
async def ask_private(session_id: UUID, data: Question, request: Request, db: DB, actor: Actor):
    return {"items": (await submit_question(session_id, data, request, db, actor, private=True))["items"]}


async def submit_question(session_id: UUID, data: Question, request: Request, db: DB, actor: Actor,
                          *, private: bool = False, rate_limited: bool = True, client_id: str | None = None,
                          window: int | None = None):
    await session_access(db, str(session_id), actor)
    if rate_limited:
        request.app.state.limiter.check(f"knowledge:{actor.person.id}", 15, 60)
    session = await lock_session(db, str(session_id))
    ensure_game_base(db, session)
    if not knowledge_active(db, session):
        raise HTTPException(409, "Activez les références documentaires et le module de la base sélectionnée")
    if not session.knowledge_base_id:
        raise HTTPException(409, "Choisissez une base de jeu dans le lobby")
    # Written questions only need the frozen base and the cloud agent, not the GPU:
    # they are available from the lobby onwards (preparation, rules checks before the game).
    jobs = await enqueue(db, session, data.question, actor=actor, private=private, tier=data.model, window=window)
    message = None
    if jobs and not private:
        # In the same transaction as the jobs: an agent cannot answer before the question shows.
        message = await post_message(db, session.id, kind="rule_question", body=data.question, client_id=client_id,
                                     sender_person_id=actor.person.id, sender_name=await person_name(db, session, actor.person.id),
                                     data={"job_ids": [job.id for job in jobs]})
    items = [job_json(job) for job in jobs]
    await db.commit()
    return {"items": items, "message": message}


async def transcribe_question(app, session, pcm: bytes) -> str:
    """Phone PCM -> lobby compute /internal/transcribe (priority 0 on the worker) -> text."""
    local_host = session.settings_json.get("compute_mode") == "local_host"
    try:
        if local_host:
            reply = await app.state.hosts.get(session.id).rpc(
                "transcribe", {"session_id": session.id, "pcm": base64.b64encode(pcm).decode()}, timeout=40)
        elif app.state.config.server_worker_enabled:
            reply = await app.state.gpu.transcribe(pcm, session.id)
        else:
            raise HTTPException(503, "Calcul hors ligne : la question vocale a besoin du PC hôte")
    except HTTPException:
        raise
    except httpx.HTTPStatusError as error:
        if error.response.status_code in {400, 413, 422}:
            raise HTTPException(422, "Question inaudible") from None
        raise HTTPException(503, "Transcription indisponible") from None
    except (httpx.HTTPError, TimeoutError):
        raise HTTPException(503, "Calcul hors ligne : la question vocale a besoin du PC hôte") from None
    text = reply.get("text") if isinstance(reply, dict) else None
    return " ".join(text.split())[:2000] if isinstance(text, str) else ""


async def run_voice_command(session_id: UUID, call, request: Request, db: DB, actor: Actor):
    _, _, manager = await session_access(db, str(session_id), actor)
    session = await lock_session(db, str(session_id))
    await run_spoken(db, request.app, session, actor.person.id, manager, str(uuid4()), call.kind, call.text)
    await db.commit()


@router.post("/api/v1/sessions/{session_id}/knowledge/voice-question", status_code=202)
async def voice_question(session_id: UUID, request: Request, db: DB, actor: Actor,
                         model: Literal["fast", "smart"] | None = None, private: bool = False,
                         as_person: UUID | None = None):
    """Push-to-talk rules question: PCM16 16 kHz mono body -> transcription -> the usual question path.

    Works outside the LIVE state (like typed questions) as long as the compute is connected.
    `as_person`: a player seated on this phone (shared phone) asks the question.
    """
    actor = await act_as(db, actor, session_id, as_person)
    session, _, _ = await session_access(db, str(session_id), actor)
    request.app.state.limiter.check(f"knowledge:{actor.person.id}", 15, 60)
    tuning = session_tuning(session.settings_json)
    pcm = await request.body()
    if len(pcm) > tuning.rag_voice_max_s * 32000:
        raise HTTPException(413, f"Question vocale limitée à {tuning.rag_voice_max_s} secondes")
    if len(pcm) < 9600 or len(pcm) % 2:
        raise HTTPException(422, "PCM16 mono 16 kHz d'au moins 0,3 seconde requis")
    ensure_game_base(db, session)
    if not knowledge_active(db, session):
        raise HTTPException(409, "Activez les références documentaires et le module de la base sélectionnée")
    if not session.knowledge_base_id:
        raise HTTPException(409, "Choisissez une base de jeu dans le lobby")
    tier = model or tuning.rag_voice_tier
    await db.commit()  # no transaction held during the transcription
    text = await transcribe_question(request.app, session, pcm)
    if not text:
        raise HTTPException(422, "Question inaudible")
    call = parse_wake(text) or parse_follow_up(text)  # the button already says who is addressed
    if not private and call and call.kind in SPOKEN_COMMANDS:
        await run_voice_command(session_id, call, request, db, actor)
        return {"question": text, "jobs": [], "items": [], "tier": tier, "command": SPOKEN_COMMANDS[call.kind]}
    if not private and unparsed_roll(text):
        return {"question": text, "jobs": [], "items": [], "tier": tier}
    if call and call.kind in {"rule", "ask"}:
        text = call.text
    window = call.count if call and call.kind == "ask" and not private else None
    result = await submit_question(session_id, Question(question=text, model=tier), request, db, actor,
                                   private=private, rate_limited=False, window=window)
    return {"question": text, "jobs": result["items"], "items": result["items"], "tier": tier}


async def mirror_answer(db, session, job):
    """A table answer also shows in the chat, for everybody."""
    result = job.result_json or {}
    asker = (await with_askers(db, session, [job]))[0]["asker"]
    await post_message(db, session.id, kind="rule_answer", sender_name="Agent", about_person_id=job.person_id,
                       body=result.get("answer") or "Je n’ai pas pu répondre à cette question.",
                       data={"asker": asker, "question": job.question, "citations": result.get("citations", []),
                             "job_id": job.id, "status": job.status,
                             **({"context_lines": result["context_lines"]} if "context_lines" in result else {})})


async def current_access(db, job, session):
    if not knowledge_active(db, session):
        return False
    if session.knowledge_base_id != job.base_id or session.knowledge_revision != job.base_revision:
        return False
    if job.utterance_id:
        utterance = await db.get(m.Utterance, job.utterance_id)
        if not utterance or utterance.superseded_by or utterance.status == "PARTIAL":
            return False
        if not asked_by_name(job) and fingerprint((utterance.text or utterance.raw_text)[:2000]) != job.source_hash:
            return False
        # Still-consented capture is required before processing the derived query.
        sources = (await db.scalars(select(m.UtteranceSource).where(m.UtteranceSource.utterance_id == utterance.id))).all()
        from .routes import check_device_consents
        for source in sources:
            device = await db.get(m.CaptureDevice, source.stream_id)
            if not device:
                return False
            try:
                await check_device_consents(db, device)
            except HTTPException:
                return False
    elif job.person_id:
        auth = await db.get(m.AuthSession, job.auth_session_id) if job.auth_session_id else None
        person = await db.get(m.Person, job.person_id)
        user = await db.get(m.User, auth.user_id) if auth and auth.user_id else None
        if not auth or not person or aware(auth.expires_at) <= now() or (auth.user_id and (not user or not user.is_active)):
            return False
        try:
            await session_access(db, session.id, Principal(auth, person, user))
        except HTTPException:
            return False
    return True


async def claim_job(app):
    async with app.state.db.sessions() as db:
        lease_expiry = now() - timedelta(seconds=90)
        await db.execute(update(m.KnowledgeJob).where(m.KnowledgeJob.status == "running",
            m.KnowledgeJob.claimed_at < lease_expiry, m.KnowledgeJob.attempts >= 3)
            .values(status="error", failure="lease_exhausted").execution_options(synchronize_session=False))
        pending = or_(m.KnowledgeJob.status == "queued",
                      (m.KnowledgeJob.status == "running") & (m.KnowledgeJob.claimed_at < lease_expiry))
        identifier = await db.scalar(select(m.KnowledgeJob.id).where(pending,
            m.KnowledgeJob.available_at <= now(), m.KnowledgeJob.attempts < 3)
            .order_by(m.KnowledgeJob.created_at).limit(1))
        if not identifier:
            await db.commit()
            return None
        result = await db.execute(update(m.KnowledgeJob).where(m.KnowledgeJob.id == identifier, pending)
            .values(status="running", claimed_at=now(), attempts=m.KnowledgeJob.attempts + 1)
            .returning(m.KnowledgeJob.id).execution_options(synchronize_session=False))
        claimed = result.scalar_one_or_none()
        await db.commit()
        return claimed


def extractive(citations):
    if not citations:
        return {"answer": "Cette information n’a pas été trouvée dans la base sélectionnée. Ses références ne couvrent pas nécessairement tous les univers ni tous les suppléments.",
                "source_ids": [], "method": "not_found", "model": None}
    selected = citations[:2]
    return {"answer": "Passages de référence retrouvés :\n\n" + "\n\n".join(c["title"] + "\n" + c["excerpt"] for c in selected),
            "source_ids": [c["id"] for c in selected], "method": "extractive", "model": None}


async def process_job(app, identifier):
    async with app.state.db.sessions() as db:
        job = await db.get(m.KnowledgeJob, identifier)
        if not job or job.status != "running":
            return
        session = await db.get(m.Session, job.session_id)
        if not session or not await current_access(db, job, session):
            job.status = "obsolete"
            await db.commit()
            return
        request = {"question": job.question, "agent": job.agent, "base_id": job.base_id, "revision": job.base_revision}
        session_id = session.id
        local_host = session.settings_json.get("compute_mode") == "local_host"
        store = catalog_for(db)
        tier = job.model_tier if job.model_tier in {"fast", "smart"} else "fast"
        # A line caught by the microphones reaches the provider only with the lobby's opt-in. No rule question
        # carries the talk around it: only a question about the transcript reads that, see read_the_table.
        remote = cloud_agents.enabled() and (not asked_by_name(job) or bool(session.settings_json.get("remote_llm_opt_in")))
    if request["agent"].startswith(TRANSCRIPT_AGENT):
        await read_the_table(app, identifier)
        return
    try:
        if store.get(request["base_id"])["revision"] != request["revision"]:
            raise ValueError("Base snapshot differs")
        hits = await asyncio.to_thread(store.search, request["base_id"], request["question"], agent=request["agent"])
        citations = [Citation.model_validate({k: v for k, v in hit.items() if k not in {"score", "record_id"}}).model_dump() for hit in hits]
        result = extractive(citations)
        generation_failure = None
        if remote:
            try:
                generated = await cloud_agents.answer_question(
                    store, request["base_id"], request["revision"], request["question"], request["agent"],
                    citations, tier=tier)
                extra = [Citation.model_validate(c).model_dump() for c in generated.pop("citations")]
                answer = KnowledgeAnswer.model_validate({**generated, "citations": []})
                known = {c["id"]: c for c in [*citations, *extra]}
                citations = [known[i] for i in answer.source_ids]
                result = answer.model_dump(mode="json", exclude={"citations"})
            except (cloud_agents.LLMError, ValueError, KeyError, TypeError) as error:
                generation_failure = "cloud_" + type(error).__name__
                log.warning("Cloud knowledge agent failed: %s", error)
        elif citations:
            payload = KnowledgeRequest(**request, citations=citations).model_dump(mode="json")
            try:
                if local_host:
                    generated = await app.state.hosts.get(session_id).rpc("knowledge", payload, timeout=40)
                else:
                    generated = await app.state.gpu.knowledge(payload)
                answer = KnowledgeAnswer.model_validate(generated)
                if not set(answer.source_ids) <= {c["id"] for c in citations} or not answer.source_ids:
                    raise ValueError("Answer cited unknown or no passages")
                result = answer.model_dump(mode="json")
            except (httpx.HTTPError, HTTPException, ValueError, TimeoutError) as error:
                # A truthful extract from the real database is still useful when
                # a local LLM is unavailable; never label it as model inference.
                generation_failure = type(error).__name__
        store.validate_citations(request["base_id"], request["revision"], citations)
    except (ValueError, OSError) as error:
        citations, result, generation_failure = [], None, type(error).__name__
    async with app.state.db.sessions() as db:
        job = await db.get(m.KnowledgeJob, identifier)
        if not job or job.status != "running":
            return
        try:
            session = await lock_session(db, job.session_id)
        except HTTPException:
            return
        if not await current_access(db, job, session):
            job.status = "obsolete"
            await db.commit()
            return
        job.failure = generation_failure
        job.status = "error" if result is None else "no_match" if result["method"] == "not_found" else "answered"
        job.result_json = {**result, "citations": [c for c in citations if c["id"] in result["source_ids"]]} if result else None
        await db.flush()
        if job.visibility == "table":
            await append_event(db, session.id, "knowledge.answer", job_json(job), "knowledge-answer:" + job.id)
            await mirror_answer(db, session, job)
        await db.commit()


async def speaker_label(db, session, row, names: dict) -> str:
    """"Player (Character)" on a seat, else the display name with the character when known."""
    key = (row.person_id, row.character_id)
    if key not in names:
        seat = seat_people(session.settings_json).get(row.person_id or "")
        person = await db.get(m.Person, row.person_id) if row.person_id and not seat else None
        character = await db.get(m.Character, row.character_id) if row.character_id and not seat else None
        label = seat_label(seat) if seat else person.display_name if person else "Inconnu"
        names[key] = f"{label} ({character.name})" if character else label
    return names[key]


async def table_lines(db, session, job) -> list[dict]:
    """The last finalized lines before the question, oldest first. Whispers and private messages live
    elsewhere; erased lines are gone; the line that asks, and its lone name, are not part of the talk."""
    window = int(job.agent.partition(":")[2])
    rows = (await db.scalars(select(m.Utterance).where(m.Utterance.session_id == session.id,
        m.Utterance.status != "PARTIAL", m.Utterance.superseded_by.is_(None), m.Utterance.created_at <= job.created_at)
        .order_by(m.Utterance.start_ms.desc(), m.Utterance.id).limit(window * 3 + 20))).all()
    lines: list[dict] = []
    names: dict = {}
    room = LINES_MAX_CHARS
    for row in rows:
        text = " ".join((row.text or row.raw_text or "").split())[:LINE_MAX_CHARS]
        call = parse_wake(row.raw_text or "")
        if row.id == job.utterance_id or not text or utterance_discarded(row) or (call and call.kind == "name"):
            continue
        line = f"{await speaker_label(db, session, row, names)} : {text}"
        room -= len(line)
        if room < 0 or len(lines) >= window:
            break
        lines.append({"id": row.id, "person_id": row.person_id, "line": line})
    return lines[::-1]


async def consented_lines(db, session, lines: list[dict]) -> list[dict]:
    """What may leave for the provider: the lobby's opt-in, then each speaker's own consent."""
    if not session.settings_json.get("remote_llm_opt_in"):
        return []
    consented: dict[str, bool] = {}
    for person_id in {line["person_id"] for line in lines if line["person_id"]}:
        consented[person_id] = bool(await consent_active(db, person_id, "remote_llm"))
    # A table-link lobby's paper covers everyone at the table: a voice nobody could name stays, as "Inconnu".
    unnamed = seat_mode(session.settings_json)
    return [line for line in lines if consented.get(line["person_id"]) or (unnamed and not line["person_id"])]


async def read_the_table(app, identifier):
    """A question about the recent transcript. No text of it is ever logged."""
    async with app.state.db.sessions() as db:
        job = await db.get(m.KnowledgeJob, identifier)
        session = await db.get(m.Session, job.session_id)
        lines = await table_lines(db, session, job)
        remote_lines = await consented_lines(db, session, lines)
        question, tier, session_id = job.question, job.model_tier, session.id
        local_host = session.settings_json.get("compute_mode") == "local_host"
    used: list[dict] = []
    result = None
    if remote_lines and cloud_agents.enabled():
        try:
            result = {**await cloud_agents.answer_from_lines(question, [row["line"] for row in remote_lines], tier=tier),
                      "method": "cloud_llm"}
            used = remote_lines
        except (cloud_agents.LLMError, ValueError, KeyError, TypeError) as error:
            log.warning("Transcript answer failed: %s", type(error).__name__)
    if result is None and lines and local_host:
        try:
            generated = await app.state.hosts.get(session_id).rpc("assistant", {
                "question": (LOCAL_READING + question)[:2000],
                "excerpts": [{"id": row["id"], "text": row["line"]} for row in lines]}, timeout=40)
            result = {"answer": str(generated["answer"])[:2000], "model": generated.get("model"), "method": "local_llm"}
            used = lines
        except (httpx.HTTPError, HTTPException, ValueError, KeyError, TypeError, TimeoutError) as error:
            log.warning("Local transcript answer failed: %s", type(error).__name__)
    async with app.state.db.sessions() as db:
        job = await db.get(m.KnowledgeJob, identifier)
        if not job or job.status != "running":
            return
        try:
            session = await lock_session(db, job.session_id)
        except HTTPException:
            return
        ids = [row["id"] for row in used]
        still = set((await db.scalars(select(m.Utterance.id).where(m.Utterance.id.in_(ids)))).all()) if ids else set()
        if not await current_access(db, job, session) or still != set(ids):
            job.status = "obsolete"
            await db.commit()
            return
        if result is None:
            job.status, job.failure = "error", "no_transcript_reader"
            await db.flush()
            await tell_unread(db, session, job, bool(lines))
            await db.commit()
            return
        job.status = "answered"
        job.result_json = {**result, "source_ids": [], "citations": [], "context_lines": len(used), "context_ids": ids}
        await db.flush()
        # The ledger is kept after an erasure: the answer repeats people's words, so it stays out of it.
        await append_event(db, session.id, "knowledge.answer", {**job_json(job), "result": None},
                           "knowledge-answer:" + job.id)
        await mirror_answer(db, session, job)
        await db.commit()


async def tell_unread(db, session, job, had_lines: bool):
    if not job.person_id:
        return
    name = await person_name(db, session, job.person_id) or "?"
    body = (f"{WAKE_NAMES[0].name} ne peut pas relire les répliques : il faut l'option de prestataire externe du lobby "
            "et le consentement des personnes, ou le PC hôte." if had_lines
            else f"{WAKE_NAMES[0].name} n'a aucune réplique récente à relire.")
    await post_message(db, session.id, kind="system", body=body, is_public=False, sender_person_id=job.person_id,
                       sender_name=name, recipients=((job.person_id, name),))


async def agent_loop(app):
    from sqlalchemy.exc import SQLAlchemyError
    while True:
        try:
            identifier = await claim_job(app)
            if identifier:
                await process_job(app, identifier)
                continue
        except SQLAlchemyError as error:
            logging.getLogger(__name__).warning("Knowledge database unavailable: %s", type(error).__name__)
        except Exception as error:
            logging.getLogger(__name__).error("Knowledge job failed: %s", type(error).__name__)
        await asyncio.sleep(0.3)


async def stop_agents(tasks):
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError):
            await task


@asynccontextmanager
async def running_agents(app):
    tasks = [asyncio.create_task(agent_loop(app)) for _ in range(2)]
    try:
        yield
    finally:
        await stop_agents(tasks)
