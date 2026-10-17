"""Direct GM messages. Intentionally absent from shared events and exports."""
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field
from sqlalchemy import and_, func, or_, select

from . import models as m
from .domain import lock_session, session_access
from .routes import DB, Actor
from .schemas import Input
from .security import aware, now

router = APIRouter(prefix="/api/v1/sessions/{session_id}/private-messages")


class SendMessage(Input):
    recipient_person_id: UUID
    body: str = Field(min_length=1, max_length=4000)
    client_id: UUID


def message_json(row):
    return {"id": row.id, "session_id": row.session_id, "sender_person_id": row.sender_person_id,
            "recipient_person_id": row.recipient_person_id, "body": row.body,
            "created_at": aware(row.created_at).isoformat(),
            "read_at": aware(row.read_at).isoformat() if row.read_at else None, "client_id": row.client_id}


@router.get("")
async def list_messages(session_id: UUID, db: DB, actor: Actor, before: UUID | None = None):
    await session_access(db, str(session_id), actor)
    # Even another GM or compute provider cannot read this conversation.
    condition = [m.PrivateMessage.session_id == str(session_id), m.PrivateMessage.visible_to(actor.person.id)]
    if before:
        cursor = await db.scalar(select(m.PrivateMessage).where(*condition, m.PrivateMessage.id == str(before)))
        if not cursor:
            raise HTTPException(404, "Message introuvable")
        condition.append(or_(m.PrivateMessage.created_at < cursor.created_at,
            and_(m.PrivateMessage.created_at == cursor.created_at, m.PrivateMessage.id < cursor.id)))
    rows = list((await db.scalars(select(m.PrivateMessage).where(*condition)
        .order_by(m.PrivateMessage.created_at.desc(), m.PrivateMessage.id.desc()).limit(101))).all())
    has_more = len(rows) > 100
    rows = rows[:100]
    unread = await db.scalar(select(func.count()).select_from(m.PrivateMessage).where(
        m.PrivateMessage.session_id == str(session_id), m.PrivateMessage.recipient_person_id == actor.person.id,
        m.PrivateMessage.read_at.is_(None)))
    return {"items": [message_json(row) for row in reversed(rows)], "unread": unread,
            "next_before": rows[-1].id if has_more else None}


@router.post("", status_code=201)
async def send_message(session_id: UUID, data: SendMessage, request: Request, db: DB, actor: Actor):
    await session_access(db, str(session_id), actor, manage=True)
    request.app.state.limiter.check(f"private-message:{actor.person.id}", 30, 60)
    await lock_session(db, str(session_id))
    existing = await db.scalar(select(m.PrivateMessage).where(m.PrivateMessage.session_id == str(session_id),
        m.PrivateMessage.sender_person_id == actor.person.id, m.PrivateMessage.client_id == str(data.client_id)))
    if existing:
        if existing.recipient_person_id != str(data.recipient_person_id) or existing.body != data.body:
            raise HTTPException(409, "Cet identifiant d’envoi a déjà été utilisé")
        return message_json(existing)
    recipient = await db.scalar(select(m.SessionParticipant).where(m.SessionParticipant.session_id == str(session_id),
        m.SessionParticipant.person_id == str(data.recipient_person_id), m.SessionParticipant.left_at.is_(None),
        m.SessionParticipant.is_player.is_(True)))
    if not recipient:
        raise HTTPException(422, "Choisissez un joueur présent dans cette partie")
    row = m.PrivateMessage(session_id=str(session_id), sender_person_id=actor.person.id,
                          recipient_person_id=recipient.person_id, body=data.body, client_id=str(data.client_id))
    db.add(row)
    await db.commit()
    return message_json(row)


@router.post("/{message_id}/read")
async def read_message(session_id: UUID, message_id: UUID, db: DB, actor: Actor):
    await session_access(db, str(session_id), actor)
    row = await db.scalar(select(m.PrivateMessage).where(m.PrivateMessage.id == str(message_id),
        m.PrivateMessage.session_id == str(session_id), m.PrivateMessage.recipient_person_id == actor.person.id))
    if not row:
        raise HTTPException(404, "Message introuvable")
    row.read_at = row.read_at or now()
    await db.commit()
    return message_json(row)
