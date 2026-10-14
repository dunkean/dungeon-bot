"""Coherent, bounded transcript exports; no plaintext/audio spill files."""
import asyncio
import hashlib
import json

import anyio
from fastapi import HTTPException
from sqlalchemy import func, select, text
from starlette.responses import StreamingResponse

from . import models as m
from .domain import event_json, lock_session, session_access, utterance_json
from .security import aware, now

PAGE_SIZE = 100
CHUNK_SIZE = 65536


async def export_access(db, session_id, actor):
    session, _, manager = await session_access(db, session_id, actor)
    campaign = await db.get(m.Campaign, session.campaign_id)
    member = await db.scalar(select(m.CampaignMembership).where(
        m.CampaignMembership.campaign_id == session.campaign_id,
        m.CampaignMembership.user_id == actor.user_id,
    )) if actor.user_id else None
    if not manager and (not member or not (
        campaign.settings_json.get("players_can_export", True) or member.permissions_json.get("can_export")
    )):
        raise HTTPException(403, "Export interdit")
    return session


async def check_current_access(db, session_id, actor, sequence):
    auth = await db.get(m.AuthSession, actor.auth.id)
    user = await db.get(m.User, actor.user_id) if actor.user_id else None
    if auth is None or aware(auth.expires_at) <= now() or (actor.user_id and (user is None or not user.is_active)):
        raise HTTPException(401, "Connexion expirée")
    await export_access(db, session_id, actor)
    erased = await db.scalar(select(func.max(m.SessionEvent.seq)).where(
        m.SessionEvent.session_id == session_id, m.SessionEvent.type == "privacy.erased",
    ))
    if erased and erased > sequence:
        raise HTTPException(409, "La confidentialité a changé ; recommencez l’export")


async def guard_export(app, session_id, actor, sequence):
    # This fresh transaction sees revocation/erasure that an export's coherent
    # read snapshot cannot see. Fail the stream instead of sending a stale tail.
    async with app.state.db.sessions() as db:
        await check_current_access(db, session_id, actor, sequence)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


async def projections(db, session_id):
    result = await db.stream_scalars(select(m.Utterance).where(m.Utterance.session_id == session_id)
                                    .order_by(m.Utterance.start_ms, m.Utterance.id)
                                    .execution_options(yield_per=PAGE_SIZE))
    try:
        async for rows in result.partitions(PAGE_SIZE):
            sources = (await db.scalars(select(m.UtteranceSource).where(
                m.UtteranceSource.utterance_id.in_([row.id for row in rows])
            ))).all()
            grouped: dict[str, list[m.UtteranceSource]] = {}
            for source in sources:
                grouped.setdefault(source.utterance_id, []).append(source)
            yield rows, grouped
    finally:
        await result.close()


async def export_chunks(app, session_id, actor, format, session_json):
    checksum = hashlib.sha256()
    try:
        async with app.state.db.sessions() as db:
            if db.bind.dialect.name == "postgresql":
                await db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            else:
                # SQLite legacy transactions don't begin on SELECT alone.
                await db.execute(text("BEGIN"))
            session = await export_access(db, session_id, actor)
            sequence = session.event_seq
            await guard_export(app, session_id, actor, sequence)
            if format == "json":
                part = b'{"schema_version":1,"session":' + encoded(session_json(session)) + b',"utterances":['
            else:
                part = (("# " if format == "md" else "") + session.title + "\n\n").encode()
            checksum.update(part)
            yield part
            first = True
            async for rows, sources in projections(db, session_id):
                await guard_export(app, session_id, actor, sequence)
                if format != "json":
                    people = dict((await db.execute(select(m.Person.id, m.Person.display_name).where(
                        m.Person.id.in_([row.person_id for row in rows if row.person_id])
                    ))).all())
                    characters = dict((await db.execute(select(m.Character.id, m.Character.name).where(
                        m.Character.id.in_([row.character_id for row in rows if row.character_id])
                    ))).all())
                for row in rows:
                    if format == "json":
                        part = (b"" if first else b",") + encoded(await utterance_json(db, row, sources.get(row.id, [])))
                    else:
                        if row.superseded_by:
                            continue
                        label = people.get(row.person_id, "Inconnu")
                        if row.character_id in characters:
                            label += f" ({characters[row.character_id]})"
                        part = f"[{row.start_ms / 1000:.1f}s] {label} · {row.category} : {row.text}\n".encode()
                    first = False
                    checksum.update(part)
                    for offset in range(0, len(part), CHUNK_SIZE):
                        yield part[offset:offset + CHUNK_SIZE]
            if format == "json":
                part = b'],"events":['
                checksum.update(part)
                yield part
                events = await db.stream_scalars(select(m.SessionEvent).where(
                    m.SessionEvent.session_id == session_id, m.SessionEvent.seq <= sequence,
                ).order_by(m.SessionEvent.seq).execution_options(yield_per=PAGE_SIZE))
                first = True
                try:
                    async for rows in events.partitions(PAGE_SIZE):
                        await guard_export(app, session_id, actor, sequence)
                        for row in rows:
                            part = (b"" if first else b",") + encoded(event_json(row))
                            first = False
                            checksum.update(part)
                            for offset in range(0, len(part), CHUNK_SIZE):
                                yield part[offset:offset + CHUNK_SIZE]
                finally:
                    await events.close()
                part = b'],"revisions":['
                checksum.update(part)
                yield part
                revisions = await db.stream_scalars(select(m.UtteranceRevision).join(m.Utterance).where(
                    m.Utterance.session_id == session_id,
                ).order_by(m.UtteranceRevision.utterance_id, m.UtteranceRevision.revision_index)
                  .execution_options(yield_per=PAGE_SIZE))
                first = True
                try:
                    async for rows in revisions.partitions(PAGE_SIZE):
                        await guard_export(app, session_id, actor, sequence)
                        for row in rows:
                            part = (b"" if first else b",") + encoded({"utterance_id": row.utterance_id,
                                "revision": row.revision_index, "text": row.text, "source_type": row.source_type,
                                "editor_id": row.editor_id, "model_id": row.model_id,
                                "created_at": aware(row.created_at).isoformat(), "metadata": row.metadata_json})
                            first = False
                            checksum.update(part)
                            for offset in range(0, len(part), CHUNK_SIZE):
                                yield part[offset:offset + CHUNK_SIZE]
                finally:
                    await revisions.close()
                tail = b"]}"
            else:
                tail = b""
            checksum.update(tail)
            # Release the read snapshot before recording completed export metadata.
            await db.rollback()
        await guard_export(app, session_id, actor, sequence)
        async with app.state.db.sessions() as db:
            await lock_session(db, session_id)
            await check_current_access(db, session_id, actor, sequence)
            db.add(m.Export(session_id=session_id, format=format, created_by=actor.user_id,
                            snapshot_seq=sequence, content_hash=checksum.hexdigest()))
            await db.commit()
        yield tail
    except HTTPException as error:
        # Headers may already be sent. Abort the download with no normal EOF;
        # never append private error details or return a misleading complete JSON.
        raise RuntimeError("Export interrupted; retry with current permissions and privacy state") from error


class ExportResponse(StreamingResponse):
    def __init__(self, iterator, slots, session_id, format):
        self.slots = slots
        self.iterator = iterator
        super().__init__(iterator, media_type="application/json" if format == "json" else "text/plain",
                         headers={"Content-Disposition": f'attachment; filename="dungeonbot-{session_id}.{format}"',
                                  "Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self.iterator.aclose()
            self.slots.release()


def export_slots():
    # Leave DB connections available for capture, privacy and ledger ACKs.
    return asyncio.Semaphore(2)
