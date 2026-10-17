from typing import Literal
from uuid import UUID

from dungeonbot_contracts import Category
from pydantic import BaseModel, ConfigDict, EmailStr, Field


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


class Register(Input):
    email: EmailStr
    password: str = Field(min_length=12, max_length=128)
    display_name: str = Field(min_length=1, max_length=100)


class Login(Input):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class ProfileEdit(Input):
    display_name: str = Field(min_length=1, max_length=100)


class CampaignSettings(Input):
    dictionary: list[str] = Field(default_factory=list, max_length=100)
    players_can_export: bool = True


class CampaignCreate(Input):
    name: str = Field(min_length=1, max_length=160)
    settings: CampaignSettings = Field(default_factory=CampaignSettings)


class CampaignEdit(Input):
    name: str | None = Field(None, min_length=1, max_length=160)
    settings: CampaignSettings | None = None


class MemberEdit(Input):
    email: EmailStr
    role: Literal["co_gm", "moderator", "player"] = "player"
    can_export: bool = False


class CharacterCreate(Input):
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["PC", "NPC"] = "PC"
    owner_person_id: UUID | None = None


class SessionSettings(Input):
    retain_audio: bool = False
    audio_retention_days: int = Field(1, ge=1, le=30)
    transcript_retention_days: int | None = Field(None, ge=1, le=3650)
    remote_llm_opt_in: bool = False


class SessionCreate(Input):
    title: str = Field(min_length=1, max_length=160)
    settings: SessionSettings = Field(default_factory=lambda: SessionSettings())
    knowledge_base_id: str | None = Field(None, min_length=1, max_length=100)


class SessionEdit(Input):
    title: str | None = Field(None, min_length=1, max_length=160)
    settings: SessionSettings | None = None
    knowledge_base_id: str | None = Field(None, min_length=1, max_length=100)


class InviteCreate(Input):
    expires_hours: int = Field(24, ge=1, le=168)
    max_uses: int = Field(1, ge=1, le=50)


class Join(Input):
    display_name: str = Field(min_length=1, max_length=100)
    character_name: str | None = Field(None, max_length=100)


class ParticipantEdit(Input):
    character_id: UUID | None = None
    role: Literal["co_gm", "moderator", "player", "guest"] | None = None
    is_player: bool | None = None
    is_compute_provider: bool | None = None


class DeviceCreate(Input):
    device_id: UUID | None = None
    name: str = Field(min_length=1, max_length=100)
    participant_ids: list[UUID] = Field(min_length=1, max_length=20)


class DeviceStatus(Input):
    status: Literal["READY", "MUTED", "REGISTERED", "SUSPENDED"]


class TicketCreate(Input):
    purpose: Literal["events", "audio"]
    device_id: UUID | None = None


class ConsentInput(Input):
    scope: Literal["capture", "voiceprint", "reference_audio", "session_audio", "remote_llm"]
    granted: bool
    policy_version: Literal[1] = 1


class Correction(Input):
    expected_revision: int = Field(ge=1)
    text: str = Field(min_length=1, max_length=12000)
    person_id: UUID | None = None
    character_id: UUID | None = None
    category: Category
    reason: str = Field("", max_length=500)


class EnrollStart(Input):
    keep_reference_audio: bool = False


class AttributionReport(Input):
    expected_revision: int = Field(ge=1)


class VoiceTestResult(Input):
    status: Literal["matched", "unknown", "insufficient_speech", "insufficient_quality", "mixed_speech"]
    model_id: str = Field(max_length=200)
    speech_seconds: float = Field(ge=0, le=10)
    score: float = Field(ge=0, le=1)
    quality: dict
