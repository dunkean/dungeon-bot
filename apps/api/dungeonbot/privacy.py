"""Personal erasure, replay guards and durable worker invalidation.

Mixed microphone material cannot be reliably split without source separation.
Erasure conservatively removes all utterances derived from affected microphones;
the preview makes this scope explicit before a user requests deletion.
"""
import asyncio

import httpx
from fastapi import HTTPException
from sqlalchemy import delete, func, or_, select, update

from . import models as m
from .domain import append_event, lock_session, save_text
from .erasure_journal import ErasureJournal
from .security import digest


async def lock_person(db, person_id):
    found = await db.scalar(
        update(m.Person).where(m.Person.id == person_id)
        .values(updated_at=m.Person.updated_at).returning(m.Person.id)
    )
    if not found:
        raise HTTPException(410, "Identité effacée")
    await db.execute(select(m.Person.id).where(m.Person.id == person_id).with_for_update())


async def remember_erasure(db, kind, identifiers):
    for identifier in sorted(set(identifiers)):
        hashed = digest(str(identifier))
        # Write-ahead intent survives a lost DB or a commit failure. Only
        # authorized erasure paths call this after validating their scope.
        if db.info.get("erasure_journal_dir"):
            ErasureJournal(db.info["erasure_journal_dir"], db.info["voice_encryption_key"]).write(kind, hashed)
        if not await db.scalar(select(m.ErasureTombstone.id).where(
            m.ErasureTombstone.kind == kind, m.ErasureTombstone.target_hash == hashed
        )):
            db.add(m.ErasureTombstone(kind=kind, target_hash=hashed))
    await db.flush()


async def queue_erasure(db, *, person_ids=(), stream_ids=(), session_ids=()):
    # A command is bounded; large histories become several idempotent commands.
    groups = [list(sorted(set(ids))) for ids in (person_ids, stream_ids, session_ids)]
    for offset in range(0, max(1, *(len(ids) for ids in groups)), 500):
        db.add(m.WorkerCommand(payload_json={
            "action": "erase", "person_ids": groups[0][offset:offset + 500],
            "stream_ids": groups[1][offset:offset + 500], "session_ids": groups[2][offset:offset + 500],
        }))


async def was_erased(db, message):
    identifiers = {
        "session": [message.session_id],
        "sealed_session": [message.session_id],
        "person": [message.person_id] if message.person_id else [],
        "utterance": [message.utterance_id] if message.utterance_id else [],
        "stream": [source.stream_id for source in message.sources],
    }
    if message.primary_stream_id:
        identifiers["stream"].append(message.primary_stream_id)
    if message.metadata.get("stream_id"):
        identifiers["stream"].append(message.metadata["stream_id"])
    if message.metadata.get("superseded_by"):
        identifiers["utterance"].append(message.metadata["superseded_by"])
    for kind, ids in identifiers.items():
        hashes = [digest(str(identifier)) for identifier in ids]
        if hashes and await db.scalar(select(m.ErasureTombstone.id).where(
            m.ErasureTombstone.kind == kind, m.ErasureTombstone.target_hash.in_(hashes)
        ).limit(1)):
            return True
    return False


async def affected_material(db, person_id):
    participants = select(m.SessionParticipant.id).where(m.SessionParticipant.person_id == person_id)
    streams = set((await db.scalars(
        select(m.CaptureDevicePerson.device_id).where(m.CaptureDevicePerson.participant_id.in_(participants))
    )).all())
    streams.update((await db.scalars(select(m.CaptureDevice.id).where(
        m.CaptureDevice.owner_participant_id.in_(participants)
    ))).all())
    sourced = select(m.UtteranceSource.utterance_id).where(m.UtteranceSource.stream_id.in_(streams))
    utterances = list((await db.scalars(select(m.Utterance).where(or_(
        m.Utterance.person_id == person_id, m.Utterance.id.in_(sourced)
    )))).all())
    sessions = set((await db.scalars(select(m.SessionParticipant.session_id).where(
        m.SessionParticipant.person_id == person_id
    ))).all())
    sessions.update(u.session_id for u in utterances)
    return sorted(streams), utterances, sorted(sessions)


def redact_json(value, targets):
    """Remove affected records, including text snapshots, from replay and outbox."""
    if isinstance(value, dict):
        if any(str(value.get(key, "")) in targets for key in (
            "id", "user_id", "owner_person_id", "person_id", "utterance_id", "device_id", "stream_id", "editor_id", "profile_id"
        )):
            return {"erased": True}
        return {key: redact_json(item, targets) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_json(item, targets) for item in value]
    return None if isinstance(value, str) and value in targets else value


async def scrub_lobby(db, person_id, sessions):
    """What the foreign keys cannot reach: the person's seat and sheet (settings_json), the whispers
    only they received, and their line in the initiative results shown to others."""
    for session_id in sessions:
        session = await lock_session(db, session_id)
        settings = dict(session.settings_json or {})
        seats = [dict(seat) for seat in settings.get("table_seats") or [] if seat.get("person_id") != person_id]
        for seat in seats:
            if seat.get("phone_holder") == person_id:
                seat.pop("phone_holder")
                seat.pop("holder_speaks_as", None)
        sheets = {key: value for key, value in (settings.get("person_sheets") or {}).items() if key != person_id}
        if "table_seats" in settings:
            settings["table_seats"] = seats
        if "person_sheets" in settings:
            settings["person_sheets"] = sheets
        if isinstance(settings.get("turns"), dict):
            settings["turns"] = turns_without(settings["turns"], person_id)
        session.settings_json = settings
        await append_event(db, session_id, "roster.changed", {}, f"roster:{m.uid()}")
    received = select(m.ChatRecipient.message_id).where(m.ChatRecipient.person_id == person_id)
    alone = select(m.ChatRecipient.message_id).group_by(m.ChatRecipient.message_id).having(func.count() == 1)
    await db.execute(delete(m.ChatMessage).where(m.ChatMessage.id.in_(received), m.ChatMessage.id.in_(alone)))
    results = await db.stream_scalars(select(m.ChatMessage).where(
        m.ChatMessage.session_id.in_(sessions), m.ChatMessage.kind.in_(["init", "save"])))
    async for row in results:
        if row.kind == "save":
            rolled = (row.data_json or {}).get("rows") or []
            left = [entry for entry in rolled if entry.get("person_id") != person_id]
            if len(left) != len(rolled):
                row.data_json = {**row.data_json, "rows": left}
                row.body = save_text(row.data_json["ability"], row.data_json.get("dc"), left)
            continue
        order = (row.data_json or {}).get("order") or []
        kept = [entry for entry in order if entry.get("person_id") != person_id]
        if len(kept) != len(order):
            row.data_json = {**row.data_json, "order": kept}
            row.body = "Initiative : " + ", ".join(f"{entry['name']} {entry['total']}" for entry in kept)


def turns_without(turns: dict, person_id: str) -> dict | None:
    """The turn order without this person, the current turn staying on whoever holds it."""
    order = turns.get("order") or []
    kept = [entry for entry in order if entry.get("person_id") != person_id]
    if not kept:
        return None
    index = int(turns.get("index") or 0)
    before = sum(1 for entry in order[:index] if entry.get("person_id") == person_id)
    return {**turns, "order": kept, "index": (index - before) % len(kept)}


async def purge_read_answers(db, sessions):
    """An answer read from the transcript repeats what people said: it goes when one of its lines goes."""
    jobs = (await db.scalars(select(m.KnowledgeJob).where(m.KnowledgeJob.session_id.in_(sessions),
                                                          m.KnowledgeJob.agent.like("transcript%")))).all()
    for job in jobs:
        lines = set((job.result_json or {}).get("context_ids") or [])
        left = set((await db.scalars(select(m.Utterance.id).where(m.Utterance.id.in_(lines)))).all()) if lines else set()
        if left != lines:
            await db.delete(job)
    await db.flush()


def chat_jobs(row) -> set[str]:
    data = row.data_json or {}
    return {str(job) for job in data.get("job_ids") or []} | ({str(data["job_id"])} if data.get("job_id") else set())


async def purge_chat_answers(db, sessions):
    """A chat answer repeats its question, and a question asked aloud repeats the transcript: both go with
    the job erased along with its utterance. An answer without any job left goes too."""
    await purge_read_answers(db, sessions)
    rows = (await db.scalars(select(m.ChatMessage).where(
        m.ChatMessage.session_id.in_(sessions), m.ChatMessage.kind.in_(["rule_answer", "rule_question"])))).all()
    jobs = {job for row in rows for job in chat_jobs(row)}
    known = set((await db.scalars(select(m.KnowledgeJob.id).where(m.KnowledgeJob.id.in_(jobs)))).all()) if jobs else set()
    gone = [row.id for row in rows if not chat_jobs(row) & known and (row.kind == "rule_answer" or chat_jobs(row))]
    if gone:
        await db.execute(delete(m.ChatMessage).where(m.ChatMessage.id.in_(gone)))


async def erase_person(db, person_id, user_id=None, *, restoring=False):
    await lock_person(db, person_id)
    from .assistant_data import purge_material

    authored = list((await db.scalars(select(m.CampaignMemory.id).where(m.CampaignMemory.author_person_id == person_id))).all())
    if authored:
        await purge_material(db, memory_ids=authored)
    streams, utterances, sessions = await affected_material(db, person_id)
    for session_id in sessions:
        await lock_session(db, session_id)
    # Re-read after acquiring session locks; include concurrent committed ASR.
    streams, utterances, sessions = await affected_material(db, person_id)
    utterance_ids = [u.id for u in utterances]
    profiles = list((await db.scalars(select(m.VoiceProfile.id).where(m.VoiceProfile.person_id == person_id))).all())
    targets = {person_id, *streams, *utterance_ids, *profiles}
    if user_id:
        targets.add(user_id)
    await remember_erasure(db, "person", [person_id])
    await erase_material(db, streams, utterance_ids, sessions, targets, user_id, person_ids=[person_id])
    await scrub_lobby(db, person_id, sessions)
    await db.execute(delete(m.CharacterSheet).where(m.CharacterSheet.character_id.in_(
        select(m.Character.id).where(m.Character.owner_person_id == person_id))))
    await db.execute(delete(m.VoiceProfile).where(m.VoiceProfile.person_id == person_id))
    # Consent FK is RESTRICT; delete profiles before their owning person.
    await db.execute(delete(m.Person).where(m.Person.id == person_id))
    if user_id:
        owns = await db.scalar(select(m.Campaign.id).where(m.Campaign.owner_user_id == user_id).limit(1))
        if restoring and owns:
            # An old snapshot can predate a transfer. Retain an inactive,
            # non-personal FK placeholder; the operator assigns a current owner.
            from .security import DUMMY_HASH
            await db.execute(delete(m.AuthSession).where(m.AuthSession.user_id == user_id))
            await db.execute(update(m.User).where(m.User.id == user_id).values(
                email=f"erased-{user_id.replace('-', '')}@invalid.invalid", password_hash=DUMMY_HASH,
                is_active=False, is_admin=False, email_verified_at=None,
            ))
        else:
            await db.execute(delete(m.User).where(m.User.id == user_id))
    return {"affected_utterances": len(utterance_ids), "affected_microphones": len(streams)}


async def erase_material(db, streams, utterance_ids, sessions, targets=(), user_id=None, *, person_ids=()):
    targets = set(targets) | set(streams) | set(utterance_ids)
    for session_id in sorted(set(sessions)):
        await lock_session(db, session_id)
    await remember_erasure(db, "stream", streams)
    await remember_erasure(db, "utterance", utterance_ids)
    if streams or person_ids:
        await queue_erasure(db, person_ids=person_ids, stream_ids=streams)
    if utterance_ids:
        from .assistant_data import purge_material

        await purge_material(db, utterance_ids, sessions)
        await db.execute(delete(m.Utterance).where(m.Utterance.id.in_(utterance_ids)))
        await purge_chat_answers(db, sessions)
    if streams:
        await db.execute(delete(m.CaptureDevice).where(m.CaptureDevice.id.in_(streams)))
    # Preserve sequence/idempotency, erase payloads which carried these records.
    events = await db.stream_scalars(select(m.SessionEvent).where(m.SessionEvent.session_id.in_(sessions)))
    async for row in events:
        redacted = redact_json(row.payload_json, targets)
        if redacted != row.payload_json:
            row.idempotency_key = "erased:" + digest(row.idempotency_key)
            row.producer_id = "privacy-redacted"
        row.payload_json = redacted
    outbox = await db.stream_scalars(select(m.OutboxEvent).where(m.OutboxEvent.aggregate_id.in_(sessions)))
    async for row in outbox:
        row.payload_json = redact_json(row.payload_json, targets)
    await db.execute(delete(m.Export).where(m.Export.session_id.in_(sessions)))
    # Human edits in other people's utterances retain their text, but remove editor identity/metadata.
    revisions = await db.stream_scalars(select(m.UtteranceRevision).join(m.Utterance).where(m.Utterance.session_id.in_(sessions)))
    async for row in revisions:
        row.metadata_json = redact_json(row.metadata_json, targets)
    # Table pipeline metadata of the remaining lines can name an erased person (speaker candidates) or phone.
    remaining = await db.stream_scalars(select(m.Utterance).where(m.Utterance.session_id.in_(sessions)))
    async for row in remaining:
        if row.metadata_json:
            redacted = redact_json(row.metadata_json, targets)
            if redacted != row.metadata_json:
                row.metadata_json = redacted
    if user_id:
        revisions = await db.stream_scalars(select(m.UtteranceRevision).where(m.UtteranceRevision.editor_id == user_id))
        async for row in revisions:
            row.editor_id = None
            row.metadata_json = {}
    for session_id in sessions:
        await append_event(db, session_id, "privacy.erased", {"resync_required": True}, f"erasure:{m.uid()}")


async def erase_session(db, session_id, *, restoring=False):
    session = await lock_session(db, session_id)
    if not restoring and session.status in {"LIVE", "PAUSED", "STOPPING"}:
        raise HTTPException(409, "Arrêtez la capture avant suppression")
    guests = list((await db.scalars(select(m.Person.id).where(m.Person.owner_session_id == session_id))).all())
    streams = list((await db.scalars(select(m.CaptureDevice.id).where(m.CaptureDevice.session_id == session_id))).all())
    await remember_erasure(db, "session", [session_id])
    await remember_erasure(db, "person", guests)
    await queue_erasure(db, person_ids=guests, stream_ids=streams, session_ids=[session_id])
    await db.execute(delete(m.VoiceProfile).where(m.VoiceProfile.person_id.in_(guests)))
    await db.execute(delete(m.Person).where(m.Person.id.in_(guests)))
    await db.execute(delete(m.Session).where(m.Session.id == session_id))


async def dispatch_commands(app):
    # Separate connection/transaction from erasure: worker callbacks need DB locks.
    async with app.state.db.sessions() as db:
        rows = list((await db.scalars(select(m.WorkerCommand).order_by(m.WorkerCommand.created_at).limit(50))).all())
        for row in rows:
            try:
                payload = dict(row.payload_json)
                if payload["action"] == "refresh_person":
                    import json

                    from cryptography.fernet import Fernet

                    from .security import now

                    person = payload["person_id"]
                    profile = await db.scalar(select(m.VoiceProfile).join(m.Consent).where(
                        m.VoiceProfile.person_id == person, m.VoiceProfile.revoked_at.is_(None),
                        m.Consent.withdrawn_at.is_(None),
                        m.VoiceProfile.expires_at.is_(None) | (m.VoiceProfile.expires_at > now()),
                    ))
                    capture = await db.scalar(select(m.Consent.id).where(
                        m.Consent.person_id == person, m.Consent.scope == "capture", m.Consent.withdrawn_at.is_(None),
                    ))
                    if not capture:
                        profile = None
                    payload["candidate"] = {
                        "person_id": person, "model_id": profile.model_id,
                        "embeddings": json.loads(Fernet(app.state.config.voice_encryption_key.encode()).decrypt(profile.embedding_ciphertext)),
                    } if profile else None
                    payload["session_ids"] = list((await db.scalars(select(m.SessionParticipant.session_id).join(m.Session).where(
                        m.SessionParticipant.person_id == person, m.SessionParticipant.left_at.is_(None),
                        m.Session.status.in_(["LIVE", "PAUSED", "STOPPING"]),
                    ))).all())
                from .host_transport import privacy_control

                result = await privacy_control(app, payload)
                expected = {"erase": "erased", "refresh_person": "refreshed", "revoke_person": "revoked"}[payload["action"]]
                if result.get(expected) is not True:
                    raise ValueError("Privacy command was not acknowledged")
                await db.delete(row)
            except (httpx.HTTPError, ValueError, TimeoutError) as error:
                row.attempts += 1
                row.last_failure = type(error).__name__
                await db.commit()
                return
            await db.commit()


async def command_loop(app):
    from sqlalchemy.exc import SQLAlchemyError

    while True:
        try:
            await dispatch_commands(app)
            app.state.privacy_failure = None
        except SQLAlchemyError as error:
            app.state.privacy_failure = type(error).__name__
        await asyncio.sleep(5)
