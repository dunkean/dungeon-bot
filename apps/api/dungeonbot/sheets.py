"""Private character data and bounded Fight Club import."""
import asyncio
from uuid import UUID

from dungeonbot_knowledge.fightclub import parse_fightclub
from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import delete, select

from . import models as m
from .domain import lock_session, session_access
from .routes import DB, Actor

router = APIRouter(prefix="/api/v1/sessions/{session_id}/sheets")
import_router = APIRouter(prefix="/api/v1/sessions/{session_id}/imports")


async def sheet_access(db, session, character_id, actor, manager):
    character = await db.get(m.Character, character_id)
    if not character or character.campaign_id != session.campaign_id:
        raise HTTPException(404, "Personnage introuvable")
    if not manager and character.owner_person_id != actor.person.id:
        raise HTTPException(403, "Cette fiche est privée")
    return character


@router.get("")
async def list_sheets(session_id: UUID, db: DB, actor: Actor):
    session, _, manager = await session_access(db, str(session_id), actor)
    query = select(m.Character, m.CharacterSheet).outerjoin(m.CharacterSheet,
        m.CharacterSheet.character_id == m.Character.id).where(m.Character.campaign_id == session.campaign_id)
    if not manager:
        query = query.where(m.Character.owner_person_id == actor.person.id)
    rows = (await db.execute(query.order_by(m.Character.name, m.Character.id))).all()
    return {"items": [{"id": char.id, "name": char.name, "kind": char.kind, "owner_person_id": char.owner_person_id,
                       "sheet": sheet.data_json if sheet else None} for char, sheet in rows]}


@router.delete("/{character_id}", status_code=204)
async def delete_sheet(session_id: UUID, character_id: UUID, db: DB, actor: Actor):
    session, _, manager = await session_access(db, str(session_id), actor)
    await sheet_access(db, session, str(character_id), actor, manager)
    await db.execute(delete(m.CharacterSheet).where(m.CharacterSheet.character_id == str(character_id)))
    await db.commit()


@import_router.post("/fightclub", status_code=201)
async def import_character(session_id: UUID, request: Request, db: DB, actor: Actor, character_id: UUID | None = None,
                           owner_person_id: UUID | None = None):
    session, _, manager = await session_access(db, str(session_id), actor)
    request.app.state.limiter.check(f"sheet-import:{actor.person.id}", 20, 60)
    try:
        data = await asyncio.to_thread(parse_fightclub, await request.body())
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    await lock_session(db, session.id)
    if character_id:
        character = await sheet_access(db, session, str(character_id), actor, manager)
    else:
        owner = str(owner_person_id) if owner_person_id else actor.person.id
        if owner != actor.person.id:
            if not manager:
                raise HTTPException(403, "Seul le MD peut importer pour un autre joueur")
            participant = await db.scalar(select(m.SessionParticipant).where(m.SessionParticipant.session_id == session.id,
                m.SessionParticipant.person_id == owner, m.SessionParticipant.left_at.is_(None)))
            if not participant:
                raise HTTPException(422, "Le propriétaire doit participer à la partie")
        character = m.Character(campaign_id=session.campaign_id, owner_person_id=owner, name=data["name"], kind="PC")
        db.add(character)
        await db.flush()
    sheet = await db.scalar(select(m.CharacterSheet).where(m.CharacterSheet.character_id == character.id))
    if sheet:
        sheet.data_json = data
    else:
        db.add(m.CharacterSheet(character_id=character.id, data_json=data))
    await db.commit()
    return {"id": character.id, "name": character.name, "sheet": data}
