from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class WorkerSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env.gpu", extra="ignore", hide_input_in_errors=True)
    app_mode: Literal["production", "demo", "test"] = "production"
    demo_transcript: str | None = Field(None, max_length=1000)
    service_secret: str = ""
    vm_url: str = "https://vm.internal"
    vm_ca_file: str | None = None
    vm_private_transport: Literal["tls", "wireguard", "loopback", "local_host"] = "tls"
    worker_event_key: str = ""
    event_spool_dir: str = "data/worker-events"
    asr_backend: Literal["voxtral_realtime", "qwen3_asr", "faster_whisper", "mock"] = "voxtral_realtime"
    asr_model: str = "mistralai/Voxtral-Mini-4B-Realtime-2602"
    asr_language: Literal["fr", "en", "auto"] = "fr"
    voxtral_url: str = "ws://127.0.0.1:8000/v1/realtime"
    voxtral_api_key: str = ""
    qwen_url: str = "ws://127.0.0.1:8001/internal/realtime"
    transcription_delay_ms: int = 480
    diar_backend: Literal["nemotron3", "mock"] = "nemotron3"
    diar_model: str = "nvidia/Nemotron-3-Diarization"
    diar_revision: str = "f667ed73aee57d40cc39428eb768b4fd87a0a29e"
    diar_device: str = "cuda:0"
    diar_streaming_mode: Literal["low_latency", "very_low_latency", "ultra_low_latency"] = "ultra_low_latency"
    diar_activity_threshold: float = Field(0.5, gt=0, lt=1)
    embedding_backend: Literal["wespeaker_onnx", "titanet", "mock"] = "wespeaker_onnx"
    embedding_model: str = "Wespeaker/wespeaker-ecapa-tdnn512-LM"
    embedding_onnx_path: str = "models/ecapa.onnx"
    embedding_sha256: str = ""
    embedding_device: str = "cuda:0"
    # Starting calibration parameters, never advertised as measured universal thresholds.
    # 0.55 measured on simulated table phones (scripts/eval_table.py): impostor p99 <= 0.44.
    speaker_min_cosine: float = Field(0.55, ge=0, le=1)
    speaker_min_margin: float = Field(0.10, ge=0, le=1)
    anonymous_speaker_refinement: bool = True
    anonymous_speaker_match_cosine: float = Field(0.78, ge=0, le=1)
    anonymous_speaker_separate_cosine: float = Field(0.65, ge=0, le=1)
    minimum_embedding_seconds: float = Field(1.5, ge=1, le=10)
    fusion_min_cosine: float = Field(0.88, ge=0, le=1)
    fusion_min_correlation: float = Field(0.60, ge=0, le=1)
    fusion_min_time_overlap: float = Field(0.50, ge=0, le=1)
    # Table phones all hear everybody: duplicates are recognised by overlapping time + same words.
    fusion_min_text_similarity: float = Field(0.60, ge=0, le=1)
    # Two clearly different voices never merge even with identical words ("oui" said by two players).
    fusion_voice_veto_cosine: float = Field(0.60, ge=0, le=1)
    # When no voiceprint matches, the phone whose level is highest relative to its own usual level
    # (by this margin) suggests its owner, marked needs_review. Never used when a voiceprint matched.
    # Off by default: on simulated tables it was wrong ~40% of the time (phones pushed around).
    phone_owner_attribution: bool = False
    phone_owner_min_margin_db: float = Field(4.0, ge=0, le=30)
    fusion_window_ms: float = 2000
    fusion_finalize_retention_seconds: float = Field(15, ge=2, le=30)
    asr_finalize_timeout_seconds: float = Field(20, ge=2, le=60)
    stream_flush_timeout_seconds: float = Field(35, ge=10, le=90)
    vad_threshold: float = Field(0.5, gt=0, lt=1)
    speech_padding_ms: int = Field(160, ge=0, le=1000)
    silence_ms: int = Field(600, ge=200, le=2000)
    max_turn_seconds: int = Field(20, ge=5, le=25)
    max_streams: int = Field(12, ge=1, le=32)
    queue_frames: int = Field(100, ge=10, le=750)
    event_queue_capacity: int = Field(1000, ge=100, le=10000)
    llm_provider: Literal["local", "remote", "disabled"] = "local"
    llm_base_url: str = "http://127.0.0.1:11434/v1"
    llm_model: str = "qwen3:4b"
    llm_api_key: str = ""
    remote_llm_enabled: bool = False
    remote_llm_provider_label: str = ""
    llm_timeout_seconds: float = 3
    text_processing_mode: Literal["legacy", "split", "cloud"] = "legacy"
    # Cloud LLM (Anthropic/OpenAI) for live correction, routing, GM assistant and rules agent.
    cloud_timeout_seconds: float = Field(12, gt=0, le=60)
    cloud_concurrency: int = Field(8, ge=1, le=32)
    cloud_context_lines: int = Field(14, ge=0, le=60)
    text_correction_url: str = "http://127.0.0.1:8003"
    text_routing_url: str = "http://127.0.0.1:8004"
    text_routing_model: str = "openjev"
    text_routing_themes: list[str] = Field(default_factory=list, max_length=24)
    text_service_timeout_seconds: float = Field(3, gt=0, le=30)
    max_clipping: float = Field(0.01, ge=0, le=1)
    min_snr_db: float = 10
    # Multi-phone "table" pipeline (docs/TABLE_PIPELINE.md). The first hello of a session picks
    # the pipeline from its tuning (pipeline_mode); table_default_pipeline applies when the hello
    # tuning has no pipeline_mode (older VM, lobby never tuned). Legacy by default so that a VM
    # unaware of the table keeps the old behaviour; the local host and .env.example set "table".
    # table_enabled=false forces the legacy per-phone pipeline everywhere (no table Whisper loaded).
    table_enabled: bool = True
    table_default_pipeline: Literal["table", "legacy"] = "legacy"
    # Startup Whisper of the shared ASR scheduler (defaults = TableTuning); a lobby's tuning can
    # reload it live (model / compute type / concurrency).
    table_asr_model: Literal["large-v3-turbo", "large-v3", "medium", "small"] = "large-v3-turbo"
    table_asr_compute_type: Literal["float16", "int8_float16"] = "float16"
    table_asr_concurrency: int = Field(2, ge=1, le=4)
    table_asr_device: str = "cuda"
    max_table_sessions: int = Field(4, ge=1, le=16)
    # Durable session archive (table pipeline): audio per phone + raw/curated transcripts + decisions.
    # Empty = disabled whatever the lobby tuning says. The local host sets it (~/dungeonbot-archive).
    table_archive_dir: str = ""
    # A table whose phones all left stays alive this long (stream reconnections, code 1012),
    # then it is flushed and closed. Bounded RAM only.
    table_idle_close_seconds: float = Field(90, ge=2, le=600)
    # Push-to-talk rules questions (/internal/transcribe).
    transcribe_min_seconds: float = Field(0.3, ge=0.1, le=5)
    transcribe_max_seconds: float = Field(30, ge=1, le=60)

    @model_validator(mode="after")
    def safe_mode(self):
        if self.anonymous_speaker_separate_cosine >= self.anonymous_speaker_match_cosine:
            raise ValueError("Anonymous speaker separation must be below the match threshold")
        if self.transcribe_min_seconds >= self.transcribe_max_seconds:
            raise ValueError("TRANSCRIBE_MIN_SECONDS must be below TRANSCRIBE_MAX_SECONDS")
        if self.vm_private_transport == "local_host":
            from urllib.parse import urlsplit

            parsed = urlsplit(self.vm_url)
            if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.username or parsed.path not in {"", "/"}:
                raise ValueError("Local host event bridge must use http://127.0.0.1")
            if (self.remote_llm_enabled or self.llm_provider == "remote") and self.text_processing_mode != "cloud":
                raise ValueError("Local host forbids remote inference")
        if self.app_mode == "production":
            if len(self.service_secret) < 32:
                raise ValueError("SERVICE_SECRET must contain at least 32 characters")
            if not self.worker_event_key:
                raise ValueError("WORKER_EVENT_KEY is required to encrypt unacknowledged events")
            if self.vm_private_transport == "tls" and not self.vm_url.startswith("https://"):
                raise ValueError("VM TLS callback requires https://")
            if self.vm_private_transport == "loopback":
                raise ValueError("loopback transport is development only")
            if "mock" in {self.asr_backend, self.diar_backend, self.embedding_backend}:
                raise ValueError("mock models forbidden in production")
        if self.text_processing_mode != "cloud" and (self.llm_provider == "remote" or (self.text_processing_mode == "split" and self.remote_llm_enabled)) and (
            not self.remote_llm_enabled or not self.remote_llm_provider_label
        ):
            raise ValueError("remote LLM requires explicit opt-in and disclosed provider")
        if self.transcription_delay_ms != 480:
            raise ValueError(
                "Change Voxtral tekken.json and document its delay before configuring a different value"
            )
        return self
