"""Multi-phone "table" pipeline: live tuning, worker status/trace and the calibration round.

docs/TABLE_PIPELINE.md sections 8-11. The VM only stores and relays: the tuning lives in
session.settings_json["table_tuning"] (DIFF against the defaults, always read through
domain.session_tuning), the worker applies it; the calibration plan lives in memory
(app.state.table_calibration) and is mirrored in `table.calibration` ledger events so every phone
shows the instruction. Nothing here logs or stores audio or transcripts.
"""
import asyncio
import json
from typing import Any
from uuid import UUID, uuid4

import httpx
from dungeonbot_contracts.table_tuning import (
    PRESETS,
    TableTuning,
    apply_patch,
    changed_keys,
    needs_reconnect,
    tuning_schema,
)
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import Field, ValidationError
from sqlalchemy import select

from . import models as m
from .consent_checks import consent_active
from .domain import (
    GAME_CONTEXT_MAX,
    MANAGERS,
    append_event,
    client_tuning,
    game_context,
    game_notes,
    lock_session,
    seat_mode,
    seat_people,
    session_access,
    session_tuning,
    tuning_diff,
)
from .host_transport import unavailable
from .routes import DB, Actor
from .schemas import Input
from .security import secret

router = APIRouter(prefix="/api/v1")

STYLE_PROMPTS = {
    "player": "Présente-toi avec ta voix normale : ton prénom, ton personnage, ce que tu attends de la partie…",
    "character": "Fais parler ton personnage avec sa voix : présente-le en quelques phrases…",
    "npc": "Fais deux ou trois voix de PNJ que tu utiliseras ce soir…",
}
RESULT_KEYS = ("ok", "speech_s", "best_stream_id", "snr_db", "gains_db", "voiceprint", "reason")


# --------------------------------------------------------------------------------------------------
# compute plumbing (local host peer or server worker)
# --------------------------------------------------------------------------------------------------
def is_local_host(session) -> bool:
    return session.settings_json.get("compute_mode") == "local_host"


async def compute_control(app, session, data: dict) -> Any:
    """POST /internal/control on the lobby's compute. Raises httpx errors (ConnectError = offline)."""
    if is_local_host(session):
        return await app.state.hosts.get(session.id).rpc("control", data)
    if not app.state.config.server_worker_enabled:
        raise unavailable()
    return await app.state.gpu.control(data)


async def compute_status(app, session, trace: bool) -> Any:
    payload = {"session_id": session.id, "trace": trace}
    if is_local_host(session):
        return await app.state.hosts.get(session.id).rpc("table_status", payload, timeout=60 if trace else 15)
    if not app.state.config.server_worker_enabled:
        raise unavailable()
    return await app.state.gpu.table_status(session.id, trace=trace)


def compute_failure(error: Exception) -> HTTPException:
    if isinstance(error, httpx.HTTPStatusError):
        code = error.response.status_code
        if code in {404, 409}:
            return HTTPException(409, "La chaîne « table » n'est pas active sur le calcul "
                                      "(partie non démarrée ou mode secours)")
        return HTTPException(502, "Le calcul a refusé la requête")
    return HTTPException(503, "Calcul hors ligne : démarrez DungeonBot Hôte ou le worker GPU")


def invalid_tuning(error: ValidationError) -> HTTPException:
    fields = sorted({".".join(str(part) for part in item["loc"]) for item in error.errors()})
    return HTTPException(422, "Réglages invalides ou hors limites : " + ", ".join(fields))


def session_lock(app, session_id: str) -> asyncio.Lock:
    locks = app.state.table_locks
    if len(locks) > 256:
        for key in [key for key, lock in locks.items() if not lock.locked()]:
            locks.pop(key, None)
    return locks.setdefault(session_id, asyncio.Lock())


# --------------------------------------------------------------------------------------------------
# tuning
# --------------------------------------------------------------------------------------------------
class TuningUpdate(Input):
    patch: dict[str, Any] = Field(default_factory=dict, max_length=200)
    preset: str | None = Field(None, max_length=40)


@router.get("/table/tuning/schema")
async def table_tuning_schema(actor: Actor):
    return tuning_schema()


@router.get("/sessions/{session_id}/table/tuning")
async def get_tuning(session_id: UUID, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, True)
    tuning = session_tuning(session.settings_json)
    return {"tuning": tuning.model_dump(), "defaults_changed": sorted(tuning_diff(tuning)),
            "client": client_tuning(tuning)}


@router.put("/sessions/{session_id}/table/tuning")
async def put_tuning(session_id: UUID, data: TuningUpdate, request: Request, db: DB, actor: Actor):
    app = request.app
    await session_access(db, str(session_id), actor, True)
    unknown = sorted(set(data.patch) - set(TableTuning.model_fields))
    if unknown:
        raise HTTPException(422, "Réglage inconnu : " + ", ".join(unknown[:5]))
    if data.preset and data.preset not in PRESETS:
        raise HTTPException(422, "Préréglage inconnu")
    async with session_lock(app, str(session_id)):
        session = await lock_session(db, str(session_id))
        old = session_tuning(session.settings_json)
        try:
            new = apply_patch(old.model_dump(), data.patch, data.preset)
        except ValidationError as error:
            raise invalid_tuning(error) from None
        changed = changed_keys(old, new)
        # Allowed in every session status (unlike PATCH /sessions, frozen during the capture).
        session.settings_json = {**session.settings_json, "table_tuning": tuning_diff(new)}
        if changed:
            client_fields = client_tuning(new)
            await append_event(db, session.id, "table.tuning", {
                "tuning": new.model_dump(), "client": client_fields, "changed": sorted(changed),
                "client_changed": any(key in client_fields for key in changed),
                "reconnect": needs_reconnect(old, new),
            }, f"table-tuning:{secret()}")
        await db.commit()
        reconnect = needs_reconnect(old, new)
        result: dict[str, Any] = {"tuning": new.model_dump(), "reconnect": reconnect, "worker": "offline"}
        try:
            reply = await compute_control(app, session, {"action": "tuning", "session_id": session.id,
                                                         "tuning": new.model_dump()})
            result["worker"] = "applied"
            if isinstance(reply, dict) and isinstance(reply.get("reconnect"), bool):
                result["reconnect"] = reply["reconnect"]
        except httpx.HTTPStatusError as error:
            if error.response.status_code in {404, 409}:
                # No table pipeline running yet: the next stream hello carries the tuning.
                result["detail"] = "Aucune chaîne table active : réglages pris en compte au démarrage"
            else:
                result["worker"] = "error"
        except httpx.ConnectError:
            pass
        except httpx.HTTPError:
            result["worker"] = "error"
        return result


# --------------------------------------------------------------------------------------------------
# game context (lobby): campaign/characters/places + summary of the previous sessions
# --------------------------------------------------------------------------------------------------
class ContextUpdate(Input):
    context: str = Field("", max_length=GAME_CONTEXT_MAX)
    previous: str = Field("", max_length=GAME_CONTEXT_MAX)
    save_to_campaign: bool = True  # next lobbies of the campaign start from this text


@router.get("/sessions/{session_id}/table/context")
async def get_context(session_id: UUID, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, True)
    campaign = await db.get(m.Campaign, session.campaign_id)
    return game_context(session.settings_json, campaign.settings_json if campaign else {})


@router.put("/sessions/{session_id}/table/context")
async def put_context(session_id: UUID, data: ContextUpdate, request: Request, db: DB, actor: Actor):
    await session_access(db, str(session_id), actor, True)
    async with session_lock(request.app, str(session_id)):
        session = await lock_session(db, str(session_id))
        value = {"context": data.context.strip(), "previous": data.previous.strip()}
        # Allowed in every status: the GM can add a name or a scene during the game.
        session.settings_json = {**session.settings_json, "game_context": value}
        if data.save_to_campaign:
            campaign = await db.get(m.Campaign, session.campaign_id)
            if campaign is not None:
                campaign.settings_json = {**(campaign.settings_json or {}), "game_context": value["context"],
                                          "last_summary": value["previous"]}
        await db.commit()
        result: dict[str, Any] = {**value, "worker": "offline"}
        try:
            reply = await compute_control(request.app, session, {
                "action": "context", "session_id": session.id, "context": game_notes(value)})
            result["worker"] = "applied" if isinstance(reply, dict) and reply.get("applied") else "stored"
        except (httpx.ConnectError, HTTPException):
            pass
        except httpx.HTTPError:
            result["worker"] = "error"
        return result


# --------------------------------------------------------------------------------------------------
# status / trace
# --------------------------------------------------------------------------------------------------
async def worker_status(request: Request, db, session, trace: bool) -> dict:
    tuning = session_tuning(session.settings_json)
    await db.commit()  # never keep a transaction open during the RPC
    try:
        data = await compute_status(request.app, session, trace)
    except httpx.HTTPStatusError as error:
        if error.response.status_code in {404, 409}:
            if tuning.pipeline_mode == "legacy":
                return {"session_id": session.id, "pipeline": "legacy", "tuning": tuning.model_dump()}
            raise HTTPException(404, "Aucun traitement « table » actif (partie non démarrée ou mode secours)") from None
        raise HTTPException(502, "Le calcul a refusé la requête") from None
    except httpx.HTTPError:
        raise HTTPException(503, "Calcul hors ligne : pas de mesures pour l'instant") from None
    if not isinstance(data, dict):
        raise HTTPException(502, "Réponse du calcul invalide")
    return data


@router.get("/sessions/{session_id}/table/status")
async def table_status(session_id: UUID, request: Request, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, True)
    return await worker_status(request, db, session, False)


@router.get("/sessions/{session_id}/table/trace")
async def table_trace(session_id: UUID, request: Request, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, True)
    data = await worker_status(request, db, session, True)
    name = f"table-trace-{session.id[:8]}.json"
    return Response(json.dumps(data, separators=(",", ":")), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# --------------------------------------------------------------------------------------------------
# calibration (section 8)
# --------------------------------------------------------------------------------------------------
def empty_calibration(seconds: int = 12) -> dict:
    return {"active": False, "index": 0, "steps": [], "seconds": seconds, "prompt": ""}


def public_calibration(state: dict) -> dict:
    return {"active": state["active"], "index": state["index"], "seconds": state["seconds"],
            "prompt": state["prompt"], "round": state.get("round"),
            "steps": [{key: step.get(key) for key in ("person_id", "name", "style", "status", "result",
                                                      "character", "step_id")} for step in state["steps"]]}


def step_prompt(step: dict) -> str:
    prompt = STYLE_PROMPTS.get(step["style"], "")
    if step["style"] == "character" and step.get("character"):
        prompt = prompt.replace("ton personnage", f"ton personnage ({step['character']})", 1)
    return prompt


async def build_plan(db, session, tuning: TableTuning) -> list[dict]:
    """Current participants x voices: players first (in joining order), GM last (player + npc)."""
    rows = (await db.execute(
        select(m.SessionParticipant, m.Person, m.Character)
        .join(m.Person, m.Person.id == m.SessionParticipant.person_id)
        .outerjoin(m.Character, m.Character.id == m.SessionParticipant.character_id)
        .where(m.SessionParticipant.session_id == session.id, m.SessionParticipant.left_at.is_(None))
        .order_by(m.SessionParticipant.joined_at, m.SessionParticipant.id)
    )).all()
    with_character = tuning.cal_styles == "player_character"
    players, managers = [], []
    seats = seat_people(session.settings_json)
    for participant, person, character in rows:
        seat = seats.get(person.id)
        if (seats or seat_mode(session.settings_json)) and seat is None:
            continue  # prepared table: the owner's screen and unseated people are not calibrated
        if seat is not None:
            if not await consent_active(db, person.id, "capture"):
                continue
            name = str(seat.get("player") or person.display_name)[:60]
            if seat.get("role") == "gm":
                managers.append((person.id, name, None, ["player"] + (["npc"] if with_character else [])))
            else:
                styles = ["player"] + (["character"] if with_character and seat.get("character") else [])
                players.append((person.id, name, str(seat.get("character") or "")[:60] or None, styles))
            continue
        manager = participant.role in MANAGERS
        # People who declined the capture are neither recorded nor attributed: no step for them.
        if (not manager and not participant.is_player) or not await consent_active(db, person.id, "capture"):
            continue
        name = person.display_name[:60]
        if manager:
            styles = ["player"] + (["npc"] if with_character else [])
            managers.append((person.id, name, None, styles))
        else:
            styles = ["player"] + (["character"] if with_character and character else [])
            players.append((person.id, name, character.name[:60] if character else None, styles))
    return [{"person_id": person_id, "name": name, "style": style, "character": character,
             "status": "pending", "result": None, "step_id": None, "attempt": 0}
            for person_id, name, character, styles in [*players, *managers] for style in styles]


def clean_result(data: Any) -> dict:
    if isinstance(data, dict) and isinstance(data.get("result"), dict):
        data = data["result"]
    data = data if isinstance(data, dict) else {}
    result = {key: data.get(key) for key in RESULT_KEYS}
    result["ok"] = data.get("ok") is True
    gains = data.get("gains_db")
    result["gains_db"] = ({str(k): float(v) for k, v in list(gains.items())[:32]
                           if isinstance(v, int | float)} if isinstance(gains, dict) else {})
    for key in ("speech_s", "snr_db"):
        result[key] = float(result[key]) if isinstance(result[key], int | float) else None
    result["voiceprint"] = result["voiceprint"] is True
    result["best_stream_id"] = str(result["best_stream_id"])[:80] if result["best_stream_id"] else None
    result["reason"] = str(result["reason"])[:200] if result["reason"] else None
    return result


async def calibration_call(app, session, op: dict) -> Any:
    try:
        return await compute_control(app, session, {"action": "calibration", "session_id": session.id,
                                                    "calibration": op})
    except httpx.HTTPError as error:
        raise compute_failure(error) from None


async def load_calibration(app, db, session_id: str, seconds: int) -> dict:
    """Memory first; after a VM restart, the last ledger mirror (never active: the GM relaunches)."""
    state = app.state.table_calibration.get(session_id)
    if state is None:
        row = await db.scalar(select(m.SessionEvent).where(
            m.SessionEvent.session_id == session_id, m.SessionEvent.type == "table.calibration",
        ).order_by(m.SessionEvent.seq.desc()).limit(1))
        state = empty_calibration(seconds)
        if row and isinstance(row.payload_json.get("steps"), list):
            payload = row.payload_json
            state = {**empty_calibration(seconds), "round": payload.get("round"), "index": payload.get("index", 0),
                     "seconds": payload.get("seconds", seconds), "steps": [
                         {**step, "attempt": 1, "status": "pending" if step.get("status") == "active" else step.get("status")}
                         for step in payload["steps"] if isinstance(step, dict)]}
        app.state.table_calibration[session_id] = state
    return state


async def publish_calibration(db, session_id: str, state: dict) -> dict:
    payload = public_calibration(state)
    await append_event(db, session_id, "table.calibration", payload, f"table-calibration:{secret()}")
    await db.commit()
    return payload


def next_pending(state: dict, after: int) -> int | None:
    return next((i for i in range(after + 1, len(state["steps"])) if state["steps"][i]["status"] == "pending"), None)


async def begin_step(app, session, state: dict, index: int) -> None:
    step = state["steps"][index]
    attempt = step.get("attempt", 0) + 1
    step_id = f"{state['round']}-{index}-{attempt}"
    await calibration_call(app, session, {"op": "start_step", "step_id": step_id,
                                          "person_id": step["person_id"], "style": step["style"]})
    step.update(attempt=attempt, step_id=step_id, status="active", result=None)
    state.update(active=True, index=index, prompt=step_prompt(step))


async def close_step(app, session, state: dict) -> None:
    """end_step on the active step: the worker applies the measured gains on success."""
    step = state["steps"][state["index"]]
    if step["status"] == "pending":  # a retry that never restarted: nothing to measure
        step["status"] = "skipped"
    if step["status"] != "active":
        return
    reply = await calibration_call(app, session, {"op": "end_step", "step_id": step["step_id"]})
    step["result"] = clean_result(reply)
    step["status"] = "done" if step["result"]["ok"] else "failed"


def finish_round(state: dict, *, skip_rest: bool) -> None:
    if skip_rest:
        for step in state["steps"]:
            if step["status"] == "pending":
                step["status"] = "skipped"
    state.update(active=False, prompt="")


class CalibrationOp(Input):
    op: str = Field(pattern="^(start|next|retry|skip|cancel|finish)$")


@router.get("/sessions/{session_id}/table/calibration")
async def get_calibration(session_id: UUID, request: Request, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor)
    state = await load_calibration(request.app, db, session.id, session_tuning(session.settings_json).cal_seconds_per_style)
    if state["active"] and session.status not in {"LIVE", "PAUSED"}:
        state.update(active=False, prompt="")
    return public_calibration(state)


@router.post("/sessions/{session_id}/table/calibration")
async def calibration_op(session_id: UUID, data: CalibrationOp, request: Request, db: DB, actor: Actor):
    app = request.app
    session, _, _ = await session_access(db, str(session_id), actor, True)
    tuning = session_tuning(session.settings_json)
    async with session_lock(app, session.id):
        session = await db.get(m.Session, session.id, populate_existing=True)
        state = await load_calibration(app, db, session.id, tuning.cal_seconds_per_style)
        if state["active"] and session.status not in {"LIVE", "PAUSED"}:
            state.update(active=False, prompt="")
        await db.commit()  # no transaction open during the worker calls
        if data.op == "start":
            if session.status != "LIVE":
                raise HTTPException(409, "La partie doit être en cours (capture démarrée) pour calibrer")
            if tuning.pipeline_mode != "table":
                raise HTTPException(409, "Calibration indisponible en mode secours (ancien traitement)")
            plan = await build_plan(db, session, tuning)
            if not plan:
                raise HTTPException(409, "Aucune personne à calibrer (consentement de capture requis)")
            await db.commit()
            if state["active"]:
                await calibration_call(app, session, {"op": "cancel"})
            fresh = {"active": False, "index": 0, "steps": plan, "seconds": tuning.cal_seconds_per_style,
                     "prompt": "", "round": uuid4().hex[:8]}
            await begin_step(app, session, fresh, 0)
            state = app.state.table_calibration[session.id] = fresh
            return await publish_calibration(db, session.id, state)
        if data.op == "cancel":
            if state["active"]:
                try:
                    await calibration_call(app, session, {"op": "cancel"})
                except HTTPException:
                    pass  # compute gone: its window died with it
                state["steps"][state["index"]]["status"] = "pending"
                finish_round(state, skip_rest=False)
                return await publish_calibration(db, session.id, state)
            return public_calibration(state)
        if not state["active"]:
            raise HTTPException(409, "Aucun tour de calibration en cours")
        index = state["index"]
        try:
            if data.op == "retry":
                await calibration_call(app, session, {"op": "cancel"})
                state["steps"][index]["status"] = "pending"
                await begin_step(app, session, state, index)
            elif data.op == "skip":
                await calibration_call(app, session, {"op": "cancel"})
                state["steps"][index]["status"] = "skipped"
                nxt = next_pending(state, index)
                if nxt is None:
                    finish_round(state, skip_rest=False)
                else:
                    await begin_step(app, session, state, nxt)
            elif data.op == "finish":
                await close_step(app, session, state)
                finish_round(state, skip_rest=True)
            else:  # next
                await close_step(app, session, state)
                nxt = next_pending(state, index)
                if nxt is None:
                    finish_round(state, skip_rest=False)
                else:
                    await begin_step(app, session, state, nxt)
        except HTTPException:
            # A step may already have been closed on the worker: keep the mirror truthful, then report.
            await publish_calibration(db, session.id, state)
            raise
        return await publish_calibration(db, session.id, state)
