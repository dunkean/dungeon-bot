"""Consent checks shared by capture and source-bound assistant reads."""
from fastapi import HTTPException
from sqlalchemy import select

from . import models as m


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
