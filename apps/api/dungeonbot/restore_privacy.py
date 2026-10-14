"""Replay recent erasure intents against a historical snapshot before reopening."""
from typing import Any

from sqlalchemy import delete, select, update

from . import models as m
from .privacy import erase_material, erase_person, erase_session
from .security import digest, now


async def synchronize_journal(db, journal):
    journal.identity(create=True)
    async for record in await db.stream_scalars(select(m.ErasureTombstone)):
        journal.write(record.kind, record.target_hash)


async def apply_journal(db, journal):
    records = journal.records()
    known = set((await db.execute(select(m.ErasureTombstone.kind, m.ErasureTombstone.target_hash))).all())
    missing = records - known
    counts: dict[str, int] = {}
    # Resolve hashes against current rows, never store deleted names/raw UUIDs
    # in the external journal. Session erasures run before their guest identities.
    scopes: list[tuple[str, Any]] = [("session", m.Session), ("person", m.Person), ("stream", m.CaptureDevice),
                        ("utterance", m.Utterance), ("profile", m.VoiceProfile), ("consent", m.Consent),
                        ("sample", m.VoiceSample), ("audio", m.RetainedAudio)]
    for kind, model in scopes:
        targets = {hashed for scope, hashed in missing if scope == kind}
        if not targets:
            continue
        ids = list((await db.scalars(select(model.id))).all())
        for identifier in ids:
            if digest(identifier) not in targets:
                continue
            row = await db.get(model, identifier, populate_existing=True)
            if not row:
                continue
            if kind == "session":
                await erase_session(db, identifier, restoring=True)
            elif kind == "person":
                await erase_person(db, identifier, row.user_id, restoring=True)
            elif kind in {"stream", "utterance"}:
                if kind == "stream":
                    utterances = list((await db.scalars(select(m.UtteranceSource.utterance_id).where(m.UtteranceSource.stream_id == identifier))).all())
                    await erase_material(db, [identifier], utterances, [row.session_id])
                else:
                    await erase_material(db, [], [identifier], [row.session_id])
            elif kind == "consent":
                row.withdrawn_at = now()
                await db.execute(delete(m.VoiceProfile).where(m.VoiceProfile.consent_id == identifier))
                await db.execute(delete(m.EnrollmentAttempt).where(m.EnrollmentAttempt.consent_id == identifier))
                if row.scope == "voiceprint":
                    db.add(m.WorkerCommand(payload_json={"action": "revoke_person", "person_id": row.person_id}))
                if row.scope == "reference_audio":
                    profiles = select(m.VoiceProfile.id).where(m.VoiceProfile.person_id == row.person_id)
                    await db.execute(delete(m.VoiceSample).where(m.VoiceSample.profile_id.in_(profiles)))
                if row.scope in {"capture", "session_audio", "remote_llm"}:
                    devices = select(m.CaptureDevicePerson.device_id).join(m.SessionParticipant).where(m.SessionParticipant.person_id == row.person_id)
                    await db.execute(update(m.CaptureDevice).where(m.CaptureDevice.id.in_(devices)).values(status="SUSPENDED"))
                    if row.scope in {"capture", "session_audio"}:
                        await db.execute(delete(m.RetainedAudio).where(m.RetainedAudio.device_id.in_(devices)))
            else:
                if kind == "profile":
                    db.add(m.WorkerCommand(payload_json={"action": "revoke_person", "person_id": row.person_id}))
                await db.delete(row)
            counts[kind] = counts.get(kind, 0) + 1
            await db.flush()
    # Include fences whose source rows were absent in this snapshot.
    for kind, hashed in sorted(missing):
        if not await db.scalar(select(m.ErasureTombstone.id).where(m.ErasureTombstone.kind == kind, m.ErasureTombstone.target_hash == hashed)):
            db.add(m.ErasureTombstone(kind=kind, target_hash=hashed))
    await db.flush()
    return counts


async def seal_restored_database(db):
    from .privacy import queue_erasure, remember_erasure

    await db.execute(delete(m.AuthSession))
    await db.execute(delete(m.WSTicket))
    await db.execute(delete(m.EnrollmentAttempt))
    await db.execute(delete(m.CampaignMembership))
    await db.execute(update(m.User).values(is_admin=False))
    await db.execute(update(m.Invitation).values(revoked_at=now()))
    await db.execute(update(m.SessionParticipant).values(left_at=now(), role="player"))
    await db.execute(update(m.CaptureDevice).values(status="SUSPENDED"))
    await db.execute(update(m.Session).where(m.Session.status.in_(["LIVE", "PAUSED", "STOPPING"])).values(status="ENDED", ended_at=now()))
    sessions = list((await db.scalars(select(m.Session.id))).all())
    await remember_erasure(db, "sealed_session", sessions)
    await queue_erasure(db, session_ids=sessions)
