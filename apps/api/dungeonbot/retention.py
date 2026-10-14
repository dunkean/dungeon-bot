import asyncio
from datetime import timedelta

from sqlalchemy import delete, select

from . import models as m
from .privacy import erase_session
from .security import now


async def purge_expired(db, guest_ttl_hours=24):
    current = now()
    expired_people = list((await db.scalars(select(m.VoiceProfile.person_id).where(m.VoiceProfile.expires_at <= current))).all())
    for person_id in sorted(set(expired_people)):
        db.add(m.WorkerCommand(payload_json={"action": "revoke_person", "person_id": person_id}))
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
                await erase_session(db, session.id)
    # Guest biometric/auth material is ephemeral even if the transcript is retained.
    guest_people = (
        await db.scalars(
            select(m.Person).where(
                m.Person.is_ephemeral.is_(True), m.Person.created_at < current - timedelta(hours=guest_ttl_hours)
            )
        )
    ).all()
    for person in guest_people:
        if await db.scalar(select(m.VoiceProfile.id).where(m.VoiceProfile.person_id == person.id)):
            db.add(m.WorkerCommand(payload_json={"action": "revoke_person", "person_id": person.id}))
        await db.execute(delete(m.VoiceProfile).where(m.VoiceProfile.person_id == person.id))
        await db.execute(delete(m.EnrollmentAttempt).where(m.EnrollmentAttempt.person_id == person.id))
    await db.commit()


async def retention_loop(app):
    while True:
        async with app.state.db.sessions() as db:
            await purge_expired(db, app.state.config.guest_ttl_hours)
        await asyncio.sleep(app.state.config.retention_interval_seconds)
