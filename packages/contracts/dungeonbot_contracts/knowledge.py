"""Game-agnostic retrieval/generation contracts; no model or D&D dependency."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Citation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=64)
    title: str = Field(max_length=400)
    excerpt: str = Field(max_length=2000)
    language: str = Field(max_length=12)
    category: str = Field(max_length=100)
    source_url: str = Field(max_length=1000)
    base_id: str = Field(max_length=100)
    revision: str = Field(max_length=100)


class KnowledgeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=2000)
    agent: Literal["rules", "lore"]
    base_id: str = Field(max_length=100)
    revision: str = Field(max_length=100)
    citations: list[Citation] = Field(max_length=4)
    # Recent table talk (corrected), oldest first, to resolve "ça", "ce sort", etc.
    context: list[str] = Field(default_factory=list, max_length=12)


class KnowledgeAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: str = Field(min_length=1, max_length=6000)
    source_ids: list[str] = Field(max_length=8)
    # local_llm/cloud_llm: grounded on cited passages; llm_knowledge: model's own knowledge, no passage.
    method: Literal["local_llm", "cloud_llm", "llm_knowledge", "extractive", "not_found"]
    model: str | None = Field(default=None, max_length=200)
    # Extra passages the agent retrieved itself from the same base (validated by the site).
    citations: list[Citation] = Field(default_factory=list, max_length=8)
