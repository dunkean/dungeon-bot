import asyncio
from datetime import timedelta

from sqlalchemy import delete, select

from . import models as m
from .security import now


async def purge_expired(db):
    current = now()
    for model, field in [
        (m.AuthSession, m.AuthSession.expires_at),
        (m.WSTicket, m.WSTicket.expires_at),
        (m.EnrollmentAttempt, m.EnrollmentAttempt.expires_at),
        (m.VoiceSample, m.VoiceSample.retention_until),
        (m.VoiceProfile, m.VoiceProfile.expires_at),
        (m.RetainedAudio, m.RetainedAudio.retention_until),
    ]:
        await db.execute(delete(model).where(field <= current))
    sessions = (await db.scalars(select(m.Session).where(m.Session.status == "ENDED"))).all()
    for session in sessions:
        days = session.settings_json.get("transcript_retention_days")
        if days and session.ended_at:
            from .security import aware

            if aware(session.ended_at) + timedelta(days=days) <= current:
                await db.execute(delete(m.Person).where(m.Person.owner_session_id == session.id))
                await db.delete(session)
    # Guest biometric/auth material is ephemeral even if the transcript is retained.
    guest_people = (
        await db.scalars(
            select(m.Person).where(
                m.Person.is_ephemeral.is_(True), m.Person.created_at < current - timedelta(hours=24)
            )
        )
    ).all()
    for person in guest_people:
        await db.execute(delete(m.VoiceProfile).where(m.VoiceProfile.person_id == person.id))
        await db.execute(delete(m.EnrollmentAttempt).where(m.EnrollmentAttempt.person_id == person.id))
    await db.commit()


async def retention_loop(app):
    while True:
        async with app.state.db.sessions() as db:
            await purge_expired(db)
        await asyncio.sleep(app.state.config.retention_interval_seconds)
