import contextlib
import json
from typing import Any
from uuid import UUID

from dungeonbot_contracts import WorkerEvent
from dungeonbot_contracts.table_tuning import TableTuning, apply_patch
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from .models import (
    Campaign,
    CampaignMembership,
    CaptureDevice,
    Character,
    Consent,
    OutboxEvent,
    Person,
    Session,
    SessionEvent,
    SessionParticipant,
    Utterance,
    UtteranceClassification,
    UtteranceRevision,
    UtteranceSource,
    VoiceProfile,
    now,
    uid,
)
from .security import Principal

MANAGERS = {"owner", "co_gm", "moderator"}

# Table pipeline tuning. Stored in session.settings_json["table_tuning"] as the DIFF against the
# defaults (so new defaults reach lobbies that never customised a field); always read through
# session_tuning() which returns a full, validated TableTuning.
CLIENT_TUNING_FIELDS = tuple(
    key for key, field in TableTuning.model_fields.items() if (field.json_schema_extra or {}).get("client")
)


GAME_CONTEXT_MAX = 4000
MAX_SEATS = 16
SEAT_PUBLIC_KEYS = ("id", "player", "character", "role", "participant_id", "person_id", "claimed_at")
INITIATIVE_BONUS_LIMIT = 50
SAVE_KEYS = ("str", "dex", "con", "int", "wis", "cha")
SAVE_MIN, SAVE_MAX = -20, 30
SAVE_LABELS = {"str": "FOR", "dex": "DEX", "con": "CON", "int": "INT", "wis": "SAG", "cha": "CHA"}


def table_seats(settings: dict | None) -> list[dict]:
    """Seats prepared by the lobby owner (player, character, role) and their claim on a phone.

    Stored in session.settings_json["table_seats"]; when present the lobby is in "seat mode": only
    seated people are recorded, attributed and calibrated (the owner's screen is not a player).
    """
    seats = (settings or {}).get("table_seats")
    if not isinstance(seats, list):
        return []
    return [dict(seat) for seat in seats if isinstance(seat, dict) and seat.get("id")][:MAX_SEATS]


def merged_saves(stored, sent: dict[str, Any] | None) -> dict[str, int]:
    """Sent values over the stored ones: a null clears a save, and a null body clears them all."""
    if sent is None:
        return {}
    unknown = sorted(set(sent) - set(SAVE_KEYS))
    if unknown:
        raise HTTPException(422, "Jet de sauvegarde inconnu : " + ", ".join(unknown))
    saves = dict(stored) if isinstance(stored, dict) else {}
    for key, value in sent.items():
        if value is None:
            saves.pop(key, None)
        elif type(value) is not int or not SAVE_MIN <= value <= SAVE_MAX:
            raise HTTPException(422, f"Jet de sauvegarde {key} : nombre entier de {SAVE_MIN} à {SAVE_MAX} attendu")
        else:
            saves[key] = value
    return saves


def save_text(ability: str, dc: int | None, rows: list[dict]) -> str:
    """Body of a secret group save: only the GM and the managers ever read it."""
    def outcome(row):
        return "" if row.get("passed") is None else " ✓" if row["passed"] else " ✗"

    head = f"Jet secret {SAVE_LABELS[ability]}" + (f" DD {dc}" if dc is not None else "")
    return head + " : " + ", ".join(f"{row['name']} {row['total']}{outcome(row)}" for row in rows)


def public_seat(seat: dict) -> dict:
    """Seat without its resume secret (hash)."""
    shown = {key: seat.get(key) for key in SEAT_PUBLIC_KEYS}
    shown["claimed"] = bool(seat.get("person_id"))
    shown["initiative_bonus"] = int(seat.get("initiative_bonus") or 0)
    return shown


async def live_voices(db: AsyncSession, person_ids) -> set[str]:
    """Among these people, those with a usable voice profile."""
    ids = [person_id for person_id in person_ids if person_id]
    if not ids:
        return set()
    return set((await db.scalars(select(VoiceProfile.person_id).where(
        VoiceProfile.person_id.in_(ids), VoiceProfile.revoked_at.is_(None),
        VoiceProfile.expires_at.is_(None) | (VoiceProfile.expires_at > now())))).all())


def cut_streams(settings: dict | None) -> set[str]:
    """Devices whose stream the organiser cut: their frames are dropped on arrival."""
    return set((settings or {}).get("cut_streams") or [])


def seat_mode(settings: dict | None) -> bool:
    """Table link lobby: only seated people are speakers (prepared or typed in by the players)."""
    return bool(table_seats(settings) or (settings or {}).get("seat_link"))


def seat_people(settings: dict | None) -> dict[str, dict]:
    """person_id -> claimed seat (empty dict when the lobby has no seats)."""
    return {str(seat["person_id"]): seat for seat in table_seats(settings) if seat.get("person_id")}


async def act_as(db: AsyncSession, actor: Principal, session_id, as_person) -> Principal:
    """A phone shared by several seated players acts for one of its companions (voiceprint
    enrollment, rules questions). Only the phone holder of that seat may do it."""
    if not as_person or str(as_person) == actor.person.id:
        return actor
    if not session_id:
        raise HTTPException(422, "Lobby requis pour agir pour un autre joueur")
    session = await db.get(Session, str(session_id))
    seat = seat_people(session.settings_json if session else {}).get(str(as_person))
    if seat is None or seat.get("phone_holder") != actor.person.id:
        raise HTTPException(403, "Ce joueur n'est pas rattaché à ce téléphone")
    person = await db.get(Person, str(as_person))
    if person is None:
        raise HTTPException(410, "Joueur effacé")
    return Principal(actor.auth, person, None)


def seat_label(seat: dict) -> str:
    label = str(seat.get("player") or "?")[:60]
    if seat.get("character"):
        label += f" ({str(seat['character'])[:60]})"
    return label


def game_context(session_settings: dict | None, campaign_settings: dict | None) -> dict[str, str]:
    """Lobby context of a game: the session's own text, else the campaign's (carried over sessions)."""
    own = (session_settings or {}).get("game_context")
    camp = campaign_settings or {}
    if isinstance(own, dict):
        return {"context": str(own.get("context") or "")[:GAME_CONTEXT_MAX],
                "previous": str(own.get("previous") or "")[:GAME_CONTEXT_MAX]}
    return {"context": str(camp.get("game_context") or "")[:GAME_CONTEXT_MAX],
            "previous": str(camp.get("last_summary") or "")[:GAME_CONTEXT_MAX]}


def game_notes(context: dict[str, str]) -> str:
    """Single text block for the worker's curation prompt."""
    parts = []
    if context.get("context", "").strip():
        parts.append(context["context"].strip())
    if context.get("previous", "").strip():
        parts.append("Résumé des séances précédentes :\n" + context["previous"].strip())
    return "\n\n".join(parts)


def session_tuning(settings: dict | None) -> TableTuning:
    """Stored diff -> full validated tuning. A corrupted field falls back to its default, never to a crash."""
    stored = (settings or {}).get("table_tuning")
    if not isinstance(stored, dict):
        return TableTuning()
    try:
        return apply_patch(stored)
    except (ValidationError, ValueError, TypeError):
        valid = {}
        for key, value in stored.items():
            try:
                apply_patch(valid, {key: value})
                valid[key] = value
            except (ValidationError, ValueError, TypeError):
                continue
        return apply_patch(valid)


def tuning_diff(tuning: TableTuning) -> dict[str, Any]:
    defaults = TableTuning().model_dump()
    return {key: value for key, value in tuning.model_dump().items() if defaults[key] != value}


def client_tuning(tuning: TableTuning) -> dict[str, Any]:
    dumped = tuning.model_dump()
    return {key: dumped[key] for key in CLIENT_TUNING_FIELDS}


# Worker metadata kept on the utterance projection (the full payload also stays in the revisions).
TABLE_METADATA_KEYS = ("pipeline", "attribution", "alternatives", "speakers", "timing", "split", "curation")
_ALTERNATIVE_KEYS = ("stream_id", "text", "level_db", "snr_db", "avg_logprob", "no_speech_prob", "filtered")
_SPEAKER_KEYS = ("person_id", "probability", "source")
_CURATION_KEYS = ("model", "speaker_changed", "discard", "latency_ms", "edits")
_SCALAR = (str, int, float, bool, type(None))


def _pick(item: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(item, dict):
        return {}
    return {key: (item[key][:2000] if isinstance(item[key], str) else item[key])
            for key in keys if key in item and isinstance(item[key], _SCALAR)}


def clean_table_metadata(metadata: Any) -> dict[str, Any]:
    """Whitelist and bound the worker metadata stored on the projection (no free-form blobs)."""
    if not isinstance(metadata, dict):
        return {}
    cleaned: dict[str, Any] = {}
    for key in TABLE_METADATA_KEYS:
        if key not in metadata:
            continue
        value = metadata[key]
        if key == "alternatives" and isinstance(value, list):
            cleaned[key] = [_pick(item, _ALTERNATIVE_KEYS) for item in value[:6]]
        elif key == "speakers" and isinstance(value, list):
            cleaned[key] = [_pick(item, _SPEAKER_KEYS) for item in value[:5]]
        elif key == "curation" and isinstance(value, dict):
            cleaned[key] = {k: ([str(e)[:200] for e in v[:20]] if isinstance(v, list) else v)
                            for k, v in _pick_curation(value).items()}
        elif key in {"timing", "split"} and isinstance(value, dict):
            cleaned[key] = {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, _SCALAR)}
        elif isinstance(value, str):
            cleaned[key] = value[:80]
    if len(json.dumps(cleaned)) > 20000:
        cleaned.pop("alternatives", None)
    return cleaned


def _pick_curation(value: dict) -> dict[str, Any]:
    return {key: value[key] for key in _CURATION_KEYS
            if key in value and (isinstance(value[key], _SCALAR) or (key == "edits" and isinstance(value[key], list)))}


def utterance_discarded(utterance) -> bool:
    return bool(((getattr(utterance, "metadata_json", None) or {}).get("curation") or {}).get("discard"))


async def campaign_access(db: AsyncSession, campaign_id: str, actor: Principal, manage=False):
    campaign = await db.get(Campaign, campaign_id)
    membership = (
        await db.scalar(
            select(CampaignMembership).where(
                CampaignMembership.campaign_id == campaign_id, CampaignMembership.user_id == actor.user_id
            )
        )
        if actor.user_id
        else None
    )
    if campaign is None or membership is None:
        raise HTTPException(404, "Campagne introuvable")
    if manage and membership.role not in MANAGERS:
        raise HTTPException(403, "Droit MJ requis")
    return campaign, membership


async def session_access(db: AsyncSession, session_id: str, actor: Principal, manage=False):
    session = await db.get(Session, session_id)
    if session is None:
        raise HTTPException(404, "Session introuvable")
    member = (
        await db.scalar(
            select(CampaignMembership).where(
                CampaignMembership.campaign_id == session.campaign_id,
                CampaignMembership.user_id == actor.user_id,
            ).execution_options(populate_existing=True)
        )
        if actor.user_id
        else None
    )
    participant = await db.scalar(
        select(SessionParticipant).where(
            SessionParticipant.session_id == session_id,
            SessionParticipant.person_id == actor.person.id,
            SessionParticipant.left_at.is_(None),
        ).execution_options(populate_existing=True)
    )
    if not member and not participant:
        raise HTTPException(404, "Session introuvable")
    manager = (member and member.role in MANAGERS) or (participant and participant.role in MANAGERS)
    if manage and not manager:
        raise HTTPException(403, "Droit MJ requis")
    return session, participant, bool(manager)


async def device_access(db, session_id, device_id, actor):
    _, participant, _ = await session_access(db, session_id, actor)
    device = await db.get(CaptureDevice, device_id)
    if (
        not device
        or device.session_id != session_id
        or not participant
        or device.owner_participant_id != participant.id
    ):
        raise HTTPException(403, "Cet appareil ne vous appartient pas")
    return device


async def compute_access(db, session_id, actor):
    """A delegated provider can manage compute without gaining GM permissions."""
    session, participant, manager = await session_access(db, session_id, actor)
    if not actor.user_id or not (manager or (participant and participant.is_compute_provider)):
        raise HTTPException(403, "Autorisation de fournir le calcul requise")
    return session, participant, manager


async def lock_session(db, session_id):
    # An UPDATE acquires a write lock on PostgreSQL AND SQLite. Held to transaction end.
    result = await db.execute(
        update(Session)
        .where(Session.id == session_id)
        .values(event_seq=Session.event_seq, updated_at=Session.updated_at)
        .returning(Session.id)
    )
    if result.scalar_one_or_none() is None:
        raise HTTPException(404, "Session introuvable")
    session = await db.get(Session, session_id, populate_existing=True)
    return session


async def append_event(
    db: AsyncSession, session_id: str, kind: str, payload: dict[str, Any], key: str, producer="api"
):
    await lock_session(db, session_id)
    existing = await db.scalar(
        select(SessionEvent).where(SessionEvent.session_id == session_id, SessionEvent.idempotency_key == key)
    )
    if existing:
        return existing
    seq = (
        await db.execute(
            update(Session)
            .where(Session.id == session_id)
            .values(event_seq=Session.event_seq + 1)
            .returning(Session.event_seq)
        )
    ).scalar_one()
    event = SessionEvent(
        session_id=session_id,
        seq=seq,
        type=kind,
        payload_json=payload,
        idempotency_key=key,
        producer_id=producer,
    )
    db.add(event)
    await db.flush()
    db.add(
        OutboxEvent(
            aggregate_id=session_id,
            source_event_id=event.id,
            kind=kind,
            payload_json={"schema_version": 1, "source_event_id": event.id, **payload},
        )
    )
    await db.flush()
    return event


async def roster_changed(db: AsyncSession, session_id: str):
    """Clients refetch the roster on this event: it carries no content."""
    await append_event(db, session_id, "roster.changed", {}, f"roster:{uid()}")


async def announce_roster(app, session_id: str):
    """Roster change seen outside a request (socket opened or closed): never fails the caller."""
    with contextlib.suppress(HTTPException, SQLAlchemyError):
        async with app.state.db.sessions() as db:
            await roster_changed(db, session_id)
            await db.commit()


def event_json(event):
    return {
        "schema_version": 1,
        "event_id": event.id,
        "session_id": event.session_id,
        "session_seq": event.seq,
        "event_type": event.type,
        "occurred_at": event.occurred_at.isoformat(),
        "received_at": event.received_at.isoformat(),
        "payload": event.payload_json,
    }


async def utterance_json(db, utterance, sources=None):
    if sources is None:
        sources = (
            await db.scalars(select(UtteranceSource).where(UtteranceSource.utterance_id == utterance.id))
        ).all()
    return {
        "utterance_id": utterance.id,
        "session_id": utterance.session_id,
        "start_ms": utterance.start_ms,
        "end_ms": utterance.end_ms,
        "person_id": utterance.person_id,
        "character_id": utterance.character_id,
        "status": utterance.status,
        "revision": utterance.revision,
        "text": utterance.text,
        "raw_text": utterance.raw_text,
        "category": utterance.category,
        "overlap": utterance.overlap,
        "speaker_confidence": utterance.confidence,
        "needs_review": utterance.needs_review,
        "model_id": utterance.model_id,
        "timing_precision": utterance.timing_precision,
        "primary_stream_id": utterance.primary_stream_id,
        "superseded_by": utterance.superseded_by,
        "metadata": utterance.metadata_json or {},
        "sources": [
            {
                k: getattr(s, k)
                for k in (
                    "stream_id",
                    "local_speaker_id",
                    "source_start_sample",
                    "source_end_sample",
                    "snr_estimate",
                    "duplicate_score",
                    "speaker_confidence",
                    "clipping",
                    "is_primary",
                )
            }
            for s in sources
        ],
    }


async def validate_attribution(db, session, person_id, character_id):
    if person_id and not await db.scalar(
        select(SessionParticipant.id).where(
            SessionParticipant.session_id == session.id, SessionParticipant.person_id == person_id
        )
    ):
        raise HTTPException(422, "Personne absente de la session")
    if character_id:
        character = await db.get(Character, character_id)
        if not character or character.campaign_id != session.campaign_id:
            raise HTTPException(422, "Personnage hors campagne")


async def ingest_worker(db: AsyncSession, message: WorkerEvent, locked_session=None):
    session_id = str(message.session_id)
    session = locked_session or await lock_session(db, session_id)
    existing = await db.scalar(
        select(SessionEvent).where(
            SessionEvent.session_id == session_id, SessionEvent.idempotency_key == message.idempotency_key
        )
    )
    if existing:
        return existing
    # READY after a restart: the worker may still be delivering the end of the previous run.
    if session.status not in {"LIVE", "PAUSED", "STOPPING", "ENDED"} and not session.started_at:
        raise HTTPException(409, "Session non démarrée")
    person_id = str(message.person_id) if message.person_id else None
    character_id = str(message.character_id) if message.character_id else None
    await validate_attribution(db, session, person_id, character_id)
    # Table pipeline: presence / phone-owner attribution is not biometric, so it only needs the capture
    # consent and the participation. A voiceprint-based attribution still needs a live voiceprint.
    biometric = not (
        message.metadata.get("pipeline") == "table" and "voiceprint" not in str(message.metadata.get("attribution", ""))
    )
    if person_id:
        current_profile = await db.scalar(
            select(VoiceProfile.id)
            .join(Consent, Consent.id == VoiceProfile.consent_id)
            .where(
                VoiceProfile.person_id == person_id,
                VoiceProfile.revoked_at.is_(None),
                Consent.withdrawn_at.is_(None),
                (VoiceProfile.expires_at.is_(None) | (VoiceProfile.expires_at > now())),
            )
        )
        capture = await db.scalar(select(Consent.id).where(
            Consent.person_id == person_id, Consent.scope == "capture", Consent.withdrawn_at.is_(None),
        ))
        participant = await db.scalar(select(SessionParticipant.id).where(
            SessionParticipant.session_id == session_id, SessionParticipant.person_id == person_id,
            SessionParticipant.left_at.is_(None),
        ))
        if (biometric and not current_profile) or not capture or not participant:
            # Reject stale cached biometric attribution after revocation. Human corrections
            # use a separate path and remain possible without voiceprint consent.
            person_id = None
            message.person_id = None
            message.speaker_confidence = 0
            message.needs_review = True
            if message.event_type == "speaker.identified":
                message.event_type = "speaker.uncertain"
    if person_id and character_id is None and message.event_type.startswith("utterance."):
        character_id = await db.scalar(
            select(SessionParticipant.character_id).where(
                SessionParticipant.session_id == session_id,
                SessionParticipant.person_id == person_id,
                SessionParticipant.left_at.is_(None),
            )
        )
        if character_id:
            message.character_id = UUID(character_id)
            message.metadata["character_source"] = "participant_declaration"
    for source in message.sources:
        device = await db.get(CaptureDevice, str(source.stream_id))
        if not device or device.session_id != session_id:
            raise HTTPException(422, "Source audio hors session")
    payload = message.model_dump(mode="json")
    if message.event_type.startswith("utterance."):
        utterance = await db.get(Utterance, str(message.utterance_id))
        if utterance and utterance.session_id != session_id:
            raise HTTPException(422, "Réplique hors session")
        if not utterance:
            utterance = Utterance(
                id=str(message.utterance_id),
                session_id=session_id,
                start_ms=message.start_ms,
                end_ms=message.end_ms,
                revision=0,
                worker_revision=0,
                status="PARTIAL",
            )
            db.add(utterance)
            await db.flush()
        utterance.revision += 1
        # Preserve ALL raw hypotheses, including obsolete and post-human ML arrivals.
        revision = UtteranceRevision(
            utterance_id=utterance.id,
            source_type=message.event_type,
            text=message.text,
            model_id=message.model_id,
            revision_index=utterance.revision,
            metadata_json=payload,
        )
        db.add(revision)
        await db.flush()
        if message.interpretation:
            interpretation = message.interpretation
            db.add(
                UtteranceClassification(
                    utterance_id=utterance.id,
                    source_revision_id=revision.id,
                    category=interpretation.category,
                    confidence=interpretation.category_confidence,
                    cleaned_text=interpretation.clean_text,
                    model_id=message.model_id,
                    needs_review=interpretation.needs_review,
                    edits=interpretation.edits,
                )
            )
        obsolete = message.revision <= utterance.worker_revision
        if not obsolete:
            utterance.worker_revision = message.revision
        if not utterance.human_locked_at and not obsolete:
            utterance.start_ms, utterance.end_ms = message.start_ms, message.end_ms
            utterance.person_id, utterance.character_id = person_id, character_id
            utterance.overlap, utterance.confidence = message.overlap, message.speaker_confidence
            utterance.needs_review = message.needs_review
            utterance.model_id, utterance.timing_precision = message.model_id, message.timing_precision
            utterance.primary_stream_id = (
                str(message.primary_stream_id) if message.primary_stream_id else None
            )
            table_meta = clean_table_metadata(message.metadata)
            if message.event_type == "utterance.final":
                utterance.metadata_json = table_meta
            elif message.event_type == "utterance.classification":
                utterance.metadata_json = {**(utterance.metadata_json or {}), **table_meta}
            elif message.event_type == "utterance.partial" and not utterance.metadata_json:
                utterance.metadata_json = table_meta
            if message.event_type in {"utterance.partial", "utterance.final"}:
                # A delayed PARTIAL cannot regress a FINAL projection.
                if message.event_type == "utterance.final" or utterance.status == "PARTIAL":
                    utterance.raw_text, utterance.text = message.text, message.text
                    utterance.status = "FINAL_ASR" if message.event_type == "utterance.final" else "PARTIAL"
            elif message.interpretation:
                utterance.text = message.interpretation.clean_text
                utterance.category = message.interpretation.category
                utterance.needs_review = message.interpretation.needs_review
                utterance.status = "INTERPRETED"
            elif message.event_type == "utterance.superseded":
                target = str(message.metadata.get("superseded_by", ""))
                other = await db.get(Utterance, target)
                if not other or other.session_id != session_id:
                    raise HTTPException(422, "Cible de fusion invalide")
                utterance.superseded_by = target
        for source in message.sources:
            old_source = await db.scalar(
                select(UtteranceSource).where(
                    UtteranceSource.utterance_id == utterance.id,
                    UtteranceSource.stream_id == str(source.stream_id),
                    UtteranceSource.source_start_sample == source.source_start_sample,
                )
            )
            values = source.model_dump(mode="json")
            if old_source:
                for key, value in values.items():
                    setattr(old_source, key, value)
            else:
                db.add(UtteranceSource(utterance_id=utterance.id, **values))
        await db.flush()
        if not utterance.human_locked_at and not obsolete and utterance.status != "PARTIAL" and not utterance.superseded_by:
            from dungeonbot_knowledge.copilot import apply_lexicon

            from .assistant_data import public_lexicon
            from .builtin_plugins import registry_for

            if registry_for(db).enabled("gm-assistant", session.settings_json):
                utterance.text, edits = apply_lexicon(utterance.text, await public_lexicon(db, session.campaign_id))
                if edits:
                    revision.metadata_json = {**revision.metadata_json, "lexicon_edits": edits}
                    payload["lexicon_edits"] = edits
        payload["utterance"] = await utterance_json(db, utterance)
        payload["automatic_update_applied"] = not utterance.human_locked_at and not obsolete
    event = await append_event(
        db, session_id, message.event_type, payload, message.idempotency_key, "gpu-worker"
    )
    if (message.event_type in {"utterance.final", "utterance.classification", "utterance.superseded"}
            and utterance and not obsolete and not utterance_discarded(utterance)):
        from .builtin_plugins import registry_for

        await registry_for(db).transcript(db, session, utterance)
    return event
