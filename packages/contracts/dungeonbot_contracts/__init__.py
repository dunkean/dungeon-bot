"""Versioned cross-service contracts. No ML dependencies belong here."""

from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .text import CorrectionResult, RoutingDecision


class Category(StrEnum):
    IN_CHARACTER = "IN_CHARACTER"
    OUT_OF_CHARACTER = "OUT_OF_CHARACTER"
    GM_NARRATION = "GM_NARRATION"
    RULES_MECHANICS = "RULES_MECHANICS"
    UNKNOWN = "UNKNOWN"


class SessionStatus(StrEnum):
    DRAFT = "DRAFT"
    READY = "READY"
    LIVE = "LIVE"
    PAUSED = "PAUSED"
    STOPPING = "STOPPING"
    ENDED = "ENDED"
    FAILED = "FAILED"


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    stream_id: UUID
    local_speaker_id: str | None = Field(None, max_length=100)
    source_start_sample: int = Field(ge=0)
    source_end_sample: int = Field(ge=0)
    snr_estimate: float | None = None
    clipping: float = Field(0, ge=0, le=1)
    duplicate_score: float = Field(0, ge=0, le=1)
    speaker_confidence: float = Field(0, ge=0, le=1)
    is_primary: bool = False

    @model_validator(mode="after")
    def ordered(self):
        if self.source_end_sample < self.source_start_sample:
            raise ValueError("reversed source sample interval")
        return self


class Interpretation(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    clean_text: str = Field(max_length=12000)
    category: Category = Category.UNKNOWN
    category_confidence: float = Field(0, ge=0, le=1)
    needs_review: bool = True
    edits: list[str] = Field(default_factory=list, max_length=100)
    narrative_character_id: UUID | None = None
    correction: CorrectionResult | None = None
    routing: RoutingDecision | None = None


class WorkerEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    schema_version: Literal[1] = 1
    session_id: UUID
    idempotency_key: str = Field(min_length=10, max_length=200)
    event_type: Literal[
        "utterance.partial",
        "utterance.final",
        "utterance.classification",
        "utterance.superseded",
        "speaker.detected",
        "speaker.identified",
        "speaker.uncertain",
        "audio.gap",
        "device.quality",
    ]
    utterance_id: UUID | None = None
    revision: int = Field(1, ge=1)
    start_ms: float = Field(0, ge=0)
    end_ms: float = Field(0, ge=0)
    person_id: UUID | None = None
    character_id: UUID | None = None
    sources: list[Source] = Field(default_factory=list, max_length=24)
    primary_stream_id: UUID | None = None
    speaker_confidence: float = Field(0, ge=0, le=1)
    overlap: bool = False
    needs_review: bool = True
    text: str = Field("", max_length=12000)
    model_id: str = Field("", max_length=200)
    timing_precision: Literal["segment", "word", "unknown"] = "segment"
    interpretation: Interpretation | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def valid_event(self):
        if self.end_ms < self.start_ms:
            raise ValueError("reversed interval")
        if self.event_type.startswith("utterance.") and self.utterance_id is None:
            raise ValueError("utterance_id required")
        if self.event_type == "utterance.classification" and self.interpretation is None:
            raise ValueError("interpretation required")
        if self.primary_stream_id and self.primary_stream_id not in [s.stream_id for s in self.sources]:
            raise ValueError("primary stream must belong to sources")
        return self


class UtteranceProjection(BaseModel):
    """Authoritative VM projection sent in timeline responses and ledger replay."""

    utterance_id: UUID
    session_id: UUID
    start_ms: float
    end_ms: float
    person_id: UUID | None
    character_id: UUID | None
    status: Literal["PARTIAL", "FINAL_ASR", "INTERPRETED", "HUMAN_CORRECTED"]
    revision: int
    text: str
    raw_text: str
    category: Category
    overlap: bool
    speaker_confidence: float
    needs_review: bool
    model_id: str
    timing_precision: str
    primary_stream_id: UUID | None
    superseded_by: UUID | None
    sources: list[Source]
    # Table pipeline: alternatives per phone, speaker candidates, curation outcome (incl. discard).
    metadata: dict[str, Any] = Field(default_factory=dict)


class LedgerPayload(BaseModel):
    model_config = ConfigDict(extra="allow")
    utterance: UtteranceProjection | None = None
    reason: str | None = None


class LedgerEvent(BaseModel):
    schema_version: Literal[1] = 1
    event_id: UUID
    session_id: UUID
    session_seq: int
    event_type: str
    occurred_at: str
    received_at: str
    payload: LedgerPayload


class TimelineCursor(BaseModel):
    start_ms: float
    utterance_id: UUID


class TimelineSnapshot(BaseModel):
    session_id: UUID
    session_seq: int
    utterances: list[UtteranceProjection]
    older_cursor: TimelineCursor | None
    total_visible: int
