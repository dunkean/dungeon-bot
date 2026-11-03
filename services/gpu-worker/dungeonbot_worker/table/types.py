"""Shared data types of the multi-phone table pipeline (see docs/TABLE_PIPELINE.md)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class Alternative:
    stream_id: str
    text: str
    level_db: float
    snr_db: float
    avg_logprob: float | None = None
    no_speech_prob: float | None = None
    filtered: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {key: (round(value, 3) if isinstance(value, float) else value) for key, value in asdict(self).items()}


@dataclass
class SpeakerCandidate:
    person_id: str | None
    probability: float
    source: str  # presence | voiceprint | presence+voiceprint | owner | calibration

    def as_dict(self) -> dict[str, Any]:
        return {"person_id": self.person_id, "probability": round(float(self.probability), 3), "source": self.source}


@dataclass
class CurationItem:
    utterance_id: str
    source_revision: int
    start_ms: float
    end_ms: float
    text: str
    alternatives: list[Alternative]
    speakers: list[SpeakerCandidate]
    person_id: str | None
    overlap: bool
    created_monotonic: float
    # Values of the published utterance.final, re-sent with the classification event.
    final_values: dict[str, Any] = field(default_factory=dict)


@dataclass
class CurationResult:
    utterance_id: str
    source_revision: int
    clean_text: str
    category: str
    confidence: float
    needs_review: bool
    person_id: str | None
    speaker_changed: bool
    discard: bool
    model_id: str
    edits: list[str] = field(default_factory=list)
    latency_ms: float | None = None

    @classmethod
    def fallback(cls, item: CurationItem, model_id: str = "curation-fallback") -> CurationResult:
        return cls(item.utterance_id, item.source_revision, item.text, "UNKNOWN", 0.0, True, item.person_id,
                   False, False, model_id)
