"""Consent checks shared by capture and source-bound assistant reads.

Table-link lobbies: the organiser collects consent on paper, so the app asks nothing and records it as
`method="paper"` rows. Every check below then works as for a consent given on screen, and withdrawing still
works. A person who has any row for a scope, withdrawn included, gets nothing automatic for it: a withdrawal
stands until that person joins again.
"""
from fastapi import HTTPException
from sqlalchemy import select

from . import models as m
from .domain import seat_mode, seat_people
from .security import digest

PAPER_SCOPES = ("capture", "voiceprint", "session_audio", "remote_llm")


async def record_paper_consent(db, person_id: str, *, rejoining: bool = False):
    """`rejoining`: this person just joined by hand, which renews what they had withdrawn."""
    from .routes import CONSENT_TEXT

    for scope in PAPER_SCOPES:
        rows = (await db.scalars(select(m.Consent).where(m.Consent.person_id == person_id, m.Consent.scope == scope))).all()
        active = any(row.withdrawn_at is None for row in rows)
        if not active and (rejoining or not rows):
            db.add(m.Consent(person_id=person_id, scope=scope, version=1, method="paper",
                             legal_text_hash=digest(CONSENT_TEXT[scope])))
    await db.flush()


def adopt_paper_consent(session):
    """Once per table-link lobby: the remote agent is on by default, and the admin may still turn it off."""
    settings = session.settings_json or {}
    if seat_mode(settings) and not settings.get("paper_consent"):
        session.settings_json = {**settings, "paper_consent": True, "remote_llm_opt_in": True}


async def adopt_paper_lobbies(db):
    """At startup: lobbies and people older than this rule must work without joining again."""
    for session in (await db.scalars(select(m.Session))).all():
        if not seat_mode(session.settings_json):
            continue
        adopt_paper_consent(session)
        people = set(seat_people(session.settings_json)) | set((await db.scalars(select(m.SessionParticipant.person_id).where(
            m.SessionParticipant.session_id == session.id, m.SessionParticipant.left_at.is_(None)))).all())
        for person_id in sorted(people):
            await record_paper_consent(db, person_id)


async def consent_active(db, person_id, scope):
    return await db.scalar(select(m.Consent).where(m.Consent.person_id == person_id,
        m.Consent.scope == scope, m.Consent.withdrawn_at.is_(None)).order_by(m.Consent.granted_at.desc()))


async def check_device_consents(db, device):
    participants = (await db.scalars(select(m.SessionParticipant).join(m.CaptureDevicePerson,
        m.CaptureDevicePerson.participant_id == m.SessionParticipant.id)
        .where(m.CaptureDevicePerson.device_id == device.id))).all()
    session = await db.get(m.Session, device.session_id, populate_existing=True)
    if not participants or not session:
        raise HTTPException(409, "Aucune personne déclarée")
    scopes = ["capture"] + (["session_audio"] if session.settings_json.get("retain_audio") else []) + (
        ["remote_llm"] if session.settings_json.get("remote_llm_opt_in") else [])
    for participant in participants:
        for scope in scopes:
            if participant.left_at or not await consent_active(db, participant.person_id, scope):
                raise HTTPException(409, f"Consentement individuel manquant : {scope}")
