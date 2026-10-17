from functools import lru_cache
from typing import Literal

from cryptography.fernet import Fernet
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)
    app_mode: Literal["production", "demo", "test"] = "production"
    database_url: str = "postgresql+asyncpg://dungeonbot@localhost/dungeonbot"
    public_origin: str = "https://dungeonbot.example.com"
    cookie_secure: bool = True
    service_secret: str = ""
    voice_encryption_key: str = ""
    gpu_url: str = "https://gpu.internal:8443"
    server_worker_enabled: bool = True
    gpu_ca_file: str | None = None
    gpu_private_transport: Literal["tls", "wireguard", "loopback"] = "tls"
    session_ttl_hours: int = 168
    guest_ttl_hours: int = 24
    ticket_ttl_seconds: int = 60
    max_devices_per_session: int = 12
    voice_sample_days: int = 7
    retention_interval_seconds: int = 3600
    erasure_journal_dir: str = "data/erasure-journal"
    worker_flush_timeout_seconds: float = Field(35, ge=10, le=90)

    @model_validator(mode="after")
    def safe_production(self):
        if self.app_mode == "production":
            if len(self.service_secret) < 32:
                raise ValueError("SERVICE_SECRET must contain at least 32 characters")
            if not self.voice_encryption_key:
                raise ValueError("VOICE_ENCRYPTION_KEY required")
            Fernet(self.voice_encryption_key.encode())
            if not self.cookie_secure or not self.public_origin.startswith("https://"):
                raise ValueError("production requires HTTPS and secure cookies")
            if self.gpu_private_transport == "tls" and not self.gpu_url.startswith("https://"):
                raise ValueError("GPU TLS transport requires https://")
            if self.gpu_private_transport == "loopback":
                raise ValueError("loopback transport is local development only")
        return self


@lru_cache
def settings():
    return Settings()
