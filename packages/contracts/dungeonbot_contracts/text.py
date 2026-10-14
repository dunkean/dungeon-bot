"""Provider-independent contracts for correction, semantic routing and future RAG."""
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class TextContract(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class TranscriptReference(TextContract):
    session_id: UUID
    utterance_id: UUID
    source_revision: int = Field(ge=1)


class TextRequest(TextContract):
    schema_version: Literal[1] = 1
    source: TranscriptReference
    raw_text: str = Field(min_length=1, max_length=12000)
    text: str = Field(min_length=1, max_length=12000)
    dictionary: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(default_factory=list, max_length=100)
    themes: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(default_factory=list, max_length=24)
    remote_opt_in: bool = False


class CorrectionResult(TextContract):
    schema_version: Literal[1] = 1
    source: TranscriptReference
    text: str = Field(min_length=1, max_length=12000)
    status: Literal["accepted", "unchanged", "rejected", "unavailable"]
    model_id: str = Field(max_length=200)
    edits: list[str] = Field(default_factory=list, max_length=100)


class SemanticAxis(TextContract):
    label: str = Field(min_length=1, max_length=80)
    confidence: float = Field(ge=0, le=1)


class RAGCandidate(TextContract):
    source: TranscriptReference
    target: Literal["rules", "campaign"]
    query: str = Field(min_length=1, max_length=12000)
    themes: list[str] = Field(default_factory=list, max_length=24)
    # A downstream consumer must recheck current campaign/session ACLs and
    # privacy generation before retrieving; this is not permission to answer.
    requires_access_check: Literal[True] = True
    requires_revision_check: Literal[True] = True


class RoutingDecision(TextContract):
    schema_version: Literal[1] = 1
    status: Literal["accepted", "unavailable"] = "accepted"
    source: TranscriptReference
    scope: SemanticAxis
    intent: SemanticAxis
    themes: list[SemanticAxis] = Field(default_factory=list, max_length=24)
    model_id: str = Field(max_length=200)
    needs_review: bool = True
    rag_candidate: RAGCandidate | None = None

    @model_validator(mode="after")
    def consistent(self):
        if self.scope.label not in {"IN_GAME", "OUT_OF_GAME", "MIXED", "UNKNOWN"}:
            raise ValueError("invalid scope")
        if self.intent.label not in {"RULES_QUESTION", "RULES_STATEMENT", "GAME_ACTION", "CHARACTER_DIALOGUE",
                                     "GM_NARRATION", "CAMPAIGN_QUESTION", "LOGISTICS", "SOCIAL_OTHER", "UNKNOWN"}:
            raise ValueError("invalid intent")
        if "UNKNOWN" in {self.scope.label, self.intent.label} and not self.needs_review:
            raise ValueError("unknown decisions require review")
        if self.rag_candidate:
            target = {"RULES_QUESTION": "rules", "CAMPAIGN_QUESTION": "campaign"}.get(self.intent.label)
            if self.status != "accepted" or self.needs_review or self.rag_candidate.source != self.source or self.rag_candidate.target != target:
                raise ValueError("unsafe RAG candidate")
            if not set(self.rag_candidate.themes) <= {theme.label for theme in self.themes}:
                raise ValueError("unselected RAG theme")
        return self
