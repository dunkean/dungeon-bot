from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    or_,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def now():
    return datetime.now(UTC)


def uid():
    return str(uuid4())


def fk(table: str, nullable=False, ondelete="CASCADE"):
    return mapped_column(
        Uuid(as_uuid=False), ForeignKey(f"{table}.id", ondelete=ondelete), nullable=nullable, index=True
    )


class Base(DeclarativeBase):
    pass


class Entity:
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=uid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class User(Entity, Base):
    __tablename__ = "users"
    email: Mapped[str] = mapped_column(String(254), unique=True)
    password_hash: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Person(Entity, Base):
    __tablename__ = "persons"
    user_id: Mapped[str | None] = fk("users", nullable=True, ondelete="SET NULL")
    display_name: Mapped[str] = mapped_column(String(100))
    is_ephemeral: Mapped[bool] = mapped_column(Boolean, default=False)
    owner_session_id: Mapped[str | None] = fk("sessions", nullable=True)


class AuthSession(Entity, Base):
    __tablename__ = "auth_sessions"
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    csrf_hash: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[str | None] = fk("users", nullable=True)
    person_id: Mapped[str] = fk("persons")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Consent(Entity, Base):
    __tablename__ = "consents"
    person_id: Mapped[str] = fk("persons")
    scope: Mapped[str] = mapped_column(String(40))
    version: Mapped[int] = mapped_column(Integer, default=1)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    method: Mapped[str] = mapped_column(String(40), default="individual_web")
    legal_text_hash: Mapped[str] = mapped_column(String(64))


class VoiceProfile(Entity, Base):
    __tablename__ = "voice_profiles"
    person_id: Mapped[str] = fk("persons")
    consent_id: Mapped[str] = fk("consents", ondelete="RESTRICT")
    model_id: Mapped[str] = mapped_column(String(200))
    embedding_ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    quality: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class VoiceSample(Entity, Base):
    __tablename__ = "voice_samples"
    profile_id: Mapped[str] = fk("voice_profiles")
    audio_ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    duration_ms: Mapped[float] = mapped_column(Float)
    retention_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Campaign(Entity, Base):
    __tablename__ = "campaigns"
    owner_user_id: Mapped[str] = fk("users", ondelete="RESTRICT")
    name: Mapped[str] = mapped_column(String(160))
    settings_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class CampaignMembership(Entity, Base):
    __tablename__ = "campaign_members"
    __table_args__ = (UniqueConstraint("campaign_id", "user_id"),)
    campaign_id: Mapped[str] = fk("campaigns")
    user_id: Mapped[str] = fk("users")
    role: Mapped[str] = mapped_column(String(32), default="player")
    permissions_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class Character(Entity, Base):
    __tablename__ = "characters"
    campaign_id: Mapped[str] = fk("campaigns")
    name: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(32), default="PC")
    owner_person_id: Mapped[str | None] = fk("persons", nullable=True, ondelete="SET NULL")


class Session(Entity, Base):
    __tablename__ = "sessions"
    campaign_id: Mapped[str] = fk("campaigns")
    title: Mapped[str] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(24), default="DRAFT")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    settings_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    version: Mapped[int] = mapped_column(Integer, default=1)
    event_seq: Mapped[int] = mapped_column(BigInteger, default=0)
    knowledge_base_id: Mapped[str | None] = mapped_column(String(100))
    knowledge_revision: Mapped[str | None] = mapped_column(String(100))


class CharacterSheet(Entity, Base):
    __tablename__ = "character_sheets"
    __table_args__ = (UniqueConstraint("character_id"),)
    character_id: Mapped[str] = fk("characters")
    data_json: Mapped[dict[str, Any]] = mapped_column(JSON)


class Initiative(Base):
    __tablename__ = "initiatives"
    session_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    round_number: Mapped[int] = mapped_column(Integer, default=0)
    active_entry_id: Mapped[str | None] = mapped_column(String(36))


class InitiativeEntry(Entity, Base):
    __tablename__ = "initiative_entries"
    session_id: Mapped[str] = fk("sessions")
    character_id: Mapped[str | None] = fk("characters", nullable=True, ondelete="SET NULL")
    name: Mapped[str] = mapped_column(String(100))
    initiative: Mapped[int] = mapped_column(Integer)
    tie_break: Mapped[int] = mapped_column(Integer, default=0)
    hidden: Mapped[bool] = mapped_column(Boolean, default=False)


class KnowledgeJob(Entity, Base):
    __tablename__ = "knowledge_jobs"
    __table_args__ = (Index("ix_knowledge_jobs_status_available", "status", "available_at"),)
    session_id: Mapped[str] = fk("sessions")
    utterance_id: Mapped[str | None] = fk("utterances", nullable=True)
    person_id: Mapped[str | None] = fk("persons", nullable=True)
    auth_session_id: Mapped[str | None] = fk("auth_sessions", nullable=True, ondelete="SET NULL")
    dedupe_key: Mapped[str] = mapped_column(String(64), unique=True)
    base_id: Mapped[str] = mapped_column(String(100))
    base_revision: Mapped[str] = mapped_column(String(100))
    agent: Mapped[str] = mapped_column(String(20))
    visibility: Mapped[str] = mapped_column(String(16), default="table", server_default="table")
    model_tier: Mapped[str] = mapped_column(String(10), default="fast", server_default="fast")
    question: Mapped[str] = mapped_column(Text)
    source_hash: Mapped[str] = mapped_column(String(64))
    source_revision: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="queued")
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    failure: Mapped[str | None] = mapped_column(String(100))


class Scenario(Entity, Base):
    __tablename__ = "scenarios"
    campaign_id: Mapped[str] = fk("campaigns")
    title: Mapped[str] = mapped_column(String(160))


class ScenarioDocument(Entity, Base):
    __tablename__ = "scenario_documents"
    scenario_id: Mapped[str] = fk("scenarios")
    filename: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(20), default="scenario")
    text: Mapped[str] = mapped_column(Text)
    revision: Mapped[str] = mapped_column(String(64))
    index_json: Mapped[dict[str, Any]] = mapped_column(JSON)


class SessionScenario(Base):
    __tablename__ = "session_scenarios"
    session_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True)
    scenario_id: Mapped[str | None] = fk("scenarios", nullable=True, ondelete="SET NULL")
    current_scene_id: Mapped[str | None] = mapped_column(String(120))
    completed_json: Mapped[list[str]] = mapped_column(JSON, default=list)
    version: Mapped[int] = mapped_column(Integer, default=1)


class PrivateMessage(Entity, Base):
    __tablename__ = "private_messages"
    session_id: Mapped[str] = fk("sessions")
    sender_person_id: Mapped[str] = fk("persons")
    recipient_person_id: Mapped[str] = fk("persons")
    body: Mapped[str] = mapped_column(Text)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    client_id: Mapped[str] = mapped_column(String(36))
    __table_args__ = (
        Index("ix_private_messages_session_created", "session_id", "created_at"),
        UniqueConstraint("session_id", "sender_person_id", "client_id"),
    )

    @classmethod
    def visible_to(cls, person_id):
        return or_(cls.sender_person_id == person_id, cls.recipient_person_id == person_id)


class ChatMessage(Entity, Base):
    """Lobby chat line. `seq` is the ledger position of its chat.message event: the read cursor.

    Deleting a person deletes what they wrote and the answers to their questions (`about_person_id`).
    """
    __tablename__ = "chat_messages"
    __table_args__ = (
        UniqueConstraint("session_id", "seq"),
        UniqueConstraint("session_id", "sender_person_id", "client_id"),
    )
    session_id: Mapped[str] = fk("sessions")
    seq: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(16))
    is_public: Mapped[bool] = mapped_column(Boolean, default=True)
    sender_person_id: Mapped[str | None] = fk("persons", nullable=True)
    sender_name: Mapped[str | None] = mapped_column(String(100))
    about_person_id: Mapped[str | None] = fk("persons", nullable=True)
    client_id: Mapped[str | None] = mapped_column(String(36))
    body: Mapped[str] = mapped_column(Text)
    data_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class ChatRecipient(Base):
    __tablename__ = "chat_recipients"
    message_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("chat_messages.id", ondelete="CASCADE"), primary_key=True)
    person_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("persons.id", ondelete="CASCADE"), primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String(100))


class CampaignMemory(Entity, Base):
    __tablename__ = "campaign_memories"
    __table_args__ = (UniqueConstraint("campaign_id", "author_person_id", "client_id"),)
    campaign_id: Mapped[str] = fk("campaigns")
    source_session_id: Mapped[str] = fk("sessions")
    author_person_id: Mapped[str] = fk("persons")
    client_id: Mapped[str] = mapped_column(String(36))
    title: Mapped[str] = mapped_column(String(160))
    body: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(24), default="fact")
    status: Mapped[str] = mapped_column(String(16), default="rumor")
    visibility: Mapped[str] = mapped_column(String(16), default="gm")
    aliases_json: Mapped[list[str]] = mapped_column(JSON, default=list)
    sources_json: Mapped[list[dict]] = mapped_column(JSON, default=list)
    version: Mapped[int] = mapped_column(Integer, default=1)


class MemoryRecipient(Base):
    __tablename__ = "memory_recipients"
    memory_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("campaign_memories.id", ondelete="CASCADE"), primary_key=True)
    person_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("persons.id", ondelete="CASCADE"), primary_key=True, index=True)


class AssistantState(Base):
    __tablename__ = "assistant_states"
    session_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    quiet: Mapped[bool] = mapped_column(Boolean, default=False)
    decisions_json: Mapped[dict] = mapped_column(JSON, default=dict)
    discovered_json: Mapped[list[str]] = mapped_column(JSON, default=list)
    recap_json: Mapped[dict | None] = mapped_column(JSON)
    recap_version: Mapped[int] = mapped_column(Integer, default=0)


class SessionParticipant(Entity, Base):
    __tablename__ = "session_participants"
    __table_args__ = (UniqueConstraint("session_id", "person_id"),)
    session_id: Mapped[str] = fk("sessions")
    person_id: Mapped[str] = fk("persons")
    role: Mapped[str] = mapped_column(String(32), default="guest")
    is_player: Mapped[bool] = mapped_column(Boolean, default=True)
    is_compute_provider: Mapped[bool] = mapped_column(Boolean, default=False)
    character_id: Mapped[str | None] = fk("characters", nullable=True, ondelete="SET NULL")
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    left_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LocalHost(Entity, Base):
    __tablename__ = "local_hosts"
    session_id: Mapped[str] = fk("sessions")
    __table_args__ = (UniqueConstraint("session_id"),)
    auth_session_id: Mapped[str] = fk("auth_sessions")
    pairing_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    pairing_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    credential_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CaptureDevice(Entity, Base):
    __tablename__ = "capture_devices"
    session_id: Mapped[str] = fk("sessions")
    owner_participant_id: Mapped[str] = fk("session_participants")
    name: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(24), default="REGISTERED")
    quality_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class CaptureDevicePerson(Base):
    __tablename__ = "capture_device_people"
    device_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("capture_devices.id", ondelete="CASCADE"), primary_key=True
    )
    participant_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("session_participants.id", ondelete="CASCADE"), primary_key=True
    )


class Invitation(Entity, Base):
    __tablename__ = "session_invitations"
    session_id: Mapped[str] = fk("sessions")
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    max_uses: Mapped[int] = mapped_column(Integer, default=1)
    uses: Mapped[int] = mapped_column(Integer, default=0)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WSTicket(Entity, Base):
    __tablename__ = "ws_tickets"
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    auth_session_id: Mapped[str] = fk("auth_sessions")
    session_id: Mapped[str] = fk("sessions")
    device_id: Mapped[str | None] = fk("capture_devices", nullable=True)
    purpose: Mapped[str] = mapped_column(String(12))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Utterance(Entity, Base):
    __tablename__ = "utterances"
    __table_args__ = (Index("ix_utterances_session_time", "session_id", "start_ms"),)
    session_id: Mapped[str] = fk("sessions")
    start_ms: Mapped[float] = mapped_column(Float)
    end_ms: Mapped[float] = mapped_column(Float)
    person_id: Mapped[str | None] = fk("persons", nullable=True, ondelete="SET NULL")
    character_id: Mapped[str | None] = fk("characters", nullable=True, ondelete="SET NULL")
    status: Mapped[str] = mapped_column(String(32), default="PARTIAL")
    overlap: Mapped[bool] = mapped_column(Boolean, default=False)
    primary_stream_id: Mapped[str | None] = fk("capture_devices", nullable=True, ondelete="SET NULL")
    confidence: Mapped[float] = mapped_column(Float, default=0)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=True)
    human_locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revision: Mapped[int] = mapped_column(Integer, default=0)
    worker_revision: Mapped[int] = mapped_column(Integer, default=0)
    text: Mapped[str] = mapped_column(Text, default="")
    raw_text: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(32), default="UNKNOWN")
    model_id: Mapped[str] = mapped_column(String(200), default="")
    timing_precision: Mapped[str] = mapped_column(String(20), default="segment")
    superseded_by: Mapped[str | None] = fk("utterances", nullable=True, ondelete="SET NULL")
    # Whitelisted worker metadata (table pipeline): alternatives, speaker candidates, curation.
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, server_default="{}")


class UtteranceSource(Entity, Base):
    __tablename__ = "utterance_sources"
    __table_args__ = (UniqueConstraint("utterance_id", "stream_id", "source_start_sample"),)
    utterance_id: Mapped[str] = fk("utterances")
    stream_id: Mapped[str] = fk("capture_devices")
    local_speaker_id: Mapped[str | None] = mapped_column(String(100))
    source_start_sample: Mapped[int] = mapped_column(BigInteger)
    source_end_sample: Mapped[int] = mapped_column(BigInteger)
    snr_estimate: Mapped[float | None] = mapped_column(Float)
    duplicate_score: Mapped[float] = mapped_column(Float, default=0)
    speaker_confidence: Mapped[float] = mapped_column(Float, default=0)
    clipping: Mapped[float] = mapped_column(Float, default=0)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)


class UtteranceRevision(Entity, Base):
    __tablename__ = "utterance_revisions"
    __table_args__ = (UniqueConstraint("utterance_id", "revision_index"),)
    utterance_id: Mapped[str] = fk("utterances")
    source_type: Mapped[str] = mapped_column(String(32))
    text: Mapped[str] = mapped_column(Text)
    editor_id: Mapped[str | None] = fk("users", nullable=True, ondelete="SET NULL")
    model_id: Mapped[str | None] = mapped_column(String(200))
    revision_index: Mapped[int] = mapped_column(Integer)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class UtteranceClassification(Entity, Base):
    __tablename__ = "utterance_labels"
    utterance_id: Mapped[str] = fk("utterances")
    source_revision_id: Mapped[str] = fk("utterance_revisions")
    category: Mapped[str] = mapped_column(String(32))
    confidence: Mapped[float] = mapped_column(Float)
    cleaned_text: Mapped[str] = mapped_column(Text)
    model_id: Mapped[str] = mapped_column(String(200))
    needs_review: Mapped[bool] = mapped_column(Boolean)
    edits: Mapped[list[str]] = mapped_column(JSON, default=list)


class SessionEvent(Entity, Base):
    __tablename__ = "session_events"
    __table_args__ = (
        UniqueConstraint("session_id", "seq"),
        UniqueConstraint("session_id", "idempotency_key"),
        Index("ix_session_events_kind_seq", "session_id", "type", "seq"),
    )
    session_id: Mapped[str] = fk("sessions")
    seq: Mapped[int] = mapped_column(BigInteger)
    type: Mapped[str] = mapped_column(String(64))
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON)
    producer_id: Mapped[str] = mapped_column(String(100))
    idempotency_key: Mapped[str] = mapped_column(String(200))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Export(Entity, Base):
    __tablename__ = "session_exports"
    session_id: Mapped[str] = fk("sessions")
    format: Mapped[str] = mapped_column(String(8))
    created_by: Mapped[str | None] = fk("users", nullable=True, ondelete="SET NULL")
    snapshot_seq: Mapped[int] = mapped_column(BigInteger)
    content_hash: Mapped[str] = mapped_column(String(64))


class OutboxEvent(Entity, Base):
    __tablename__ = "outbox_events"
    aggregate_id: Mapped[str] = fk("sessions")
    source_event_id: Mapped[str] = fk("session_events")
    kind: Mapped[str] = mapped_column(String(64))
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON)
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RetainedAudio(Entity, Base):
    __tablename__ = "retained_audio"
    session_id: Mapped[str] = fk("sessions")
    device_id: Mapped[str] = fk("capture_devices")
    start_sample: Mapped[int] = mapped_column(BigInteger)
    end_sample: Mapped[int] = mapped_column(BigInteger)
    start_ms: Mapped[float] = mapped_column(Float)
    end_ms: Mapped[float] = mapped_column(Float)
    audio_ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    retention_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class EnrollmentAttempt(Entity, Base):
    __tablename__ = "enrollment_attempts"
    person_id: Mapped[str] = fk("persons")
    consent_id: Mapped[str] = fk("consents", ondelete="CASCADE")
    keep_reference_audio: Mapped[bool] = mapped_column(Boolean, default=False)
    takes_ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ErasureTombstone(Entity, Base):
    """Only one-way identifier hashes survive deletion to reject stale replay."""
    __tablename__ = "erasure_tombstones"
    __table_args__ = (UniqueConstraint("kind", "target_hash"),)
    kind: Mapped[str] = mapped_column(String(16))
    target_hash: Mapped[str] = mapped_column(String(64))


class WorkerCommand(Entity, Base):
    """Transactional privacy outbox, independent of deleted session/person rows."""
    __tablename__ = "worker_commands"
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_failure: Mapped[str | None] = mapped_column(String(80))
