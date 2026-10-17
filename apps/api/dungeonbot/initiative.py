"""Versioned initiative commands. No hidden combat data enters shared events."""
import secrets
from typing import Literal
from uuid import UUID

from dungeonbot_knowledge.initiative import advance, ordered, public_state
from fastapi import APIRouter, HTTPException
from pydantic import Field
from sqlalchemy import delete, select

from . import models as m
from .domain import lock_session, session_access
from .routes import DB, Actor
from .schemas import Input

router = APIRouter(prefix="/api/v1/sessions/{session_id}/initiative")


class Entry(Input):
    expected_version: int = Field(ge=0)
    name: str = Field(min_length=1, max_length=100)
    initiative: int | None = Field(None, ge=-1000, le=1000)
    bonus: int = Field(0, ge=-100, le=100)
    tie_break: int = Field(0, ge=-1000, le=1000)
    hidden: bool = False
    character_id: UUID | None = None


class Command(Input):
    expected_version: int = Field(ge=0)
    action: Literal["start", "next", "previous", "stop", "clear", "remove", "reveal"]
    entry_id: UUID | None = None


def entry_json(row):
    return {"id": row.id, "name": row.name, "initiative": row.initiative, "tie_break": row.tie_break,
            "hidden": row.hidden, "character_id": row.character_id}


async def entries(db, session_id):
    return list((await db.scalars(select(m.InitiativeEntry).where(m.InitiativeEntry.session_id == session_id))).all())


async def state_for_write(db, session_id, expected):
    await lock_session(db, session_id)
    state = await db.get(m.Initiative, session_id)
    if (state.version if state else 0) != expected:
        raise HTTPException(409, "L’initiative a changé ; actualisez avant de modifier")
    if not state:
        state = m.Initiative(session_id=session_id, version=0, round_number=0)
        db.add(state)
        await db.flush()
    state.version += 1
    return state


@router.get("")
async def get_initiative(session_id: UUID, db: DB, actor: Actor):
    _, _, manager = await session_access(db, str(session_id), actor)
    state = await db.get(m.Initiative, str(session_id))
    result = public_state([entry_json(row) for row in await entries(db, str(session_id))],
        state.active_entry_id if state else None, state.round_number if state else 0, manager=manager)
    return {**result, "version": state.version if state else 0}


@router.post("/entries", status_code=201)
async def add_entry(session_id: UUID, data: Entry, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, manage=True)
    state = await state_for_write(db, session.id, data.expected_version)
    rows = await entries(db, session.id)
    if len(rows) >= 100:
        raise HTTPException(409, "Limite de 100 combattants")
    if data.character_id:
        character = await db.get(m.Character, str(data.character_id))
        if not character or character.campaign_id != session.campaign_id:
            raise HTTPException(422, "Personnage étranger à cette campagne")
    roll = secrets.randbelow(20) + 1 if data.initiative is None else None
    row = m.InitiativeEntry(session_id=session.id, name=data.name, character_id=str(data.character_id) if data.character_id else None,
        initiative=roll + data.bonus if roll is not None else data.initiative, tie_break=data.tie_break, hidden=data.hidden)
    db.add(row)
    await db.commit()
    return {"version": state.version, "entry": entry_json(row), "roll": roll}


@router.post("/commands")
async def command(session_id: UUID, data: Command, db: DB, actor: Actor):
    await session_access(db, str(session_id), actor, manage=True)
    state = await state_for_write(db, str(session_id), data.expected_version)
    rows = await entries(db, str(session_id))
    items = [entry_json(row) for row in rows]
    if data.action == "clear":
        await db.execute(delete(m.InitiativeEntry).where(m.InitiativeEntry.session_id == str(session_id)))
        state.active_entry_id, state.round_number = None, 0
    elif data.action == "stop":
        state.active_entry_id, state.round_number = None, 0
    elif data.action in {"remove", "reveal"}:
        row = next((r for r in rows if r.id == str(data.entry_id)), None)
        if not row:
            raise HTTPException(404, "Combattant introuvable")
        if data.action == "reveal":
            row.hidden = False
        else:
            if row.id == state.active_entry_id:
                successor, round_number = advance(items, row.id, state.round_number)
                state.active_entry_id = successor if len(rows) > 1 else None
                state.round_number = round_number if len(rows) > 1 else 0
            await db.delete(row)
    else:
        if data.action == "start":
            if not rows:
                raise HTTPException(409, "Ajoutez un combattant avant de commencer")
            state.active_entry_id, state.round_number = ordered(items)[0]["id"], 1
        elif not state.active_entry_id:
            raise HTTPException(409, "Démarrez l’initiative")
        else:
            state.active_entry_id, state.round_number = advance(items, state.active_entry_id, state.round_number,
                -1 if data.action == "previous" else 1)
    await db.commit()
    return {"version": state.version}
