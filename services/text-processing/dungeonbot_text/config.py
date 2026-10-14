from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class TextSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=(".env", ".env.text"), extra="ignore", hide_input_in_errors=True)
    service_secret: str = ""
    correction_provider: Literal["local", "remote", "disabled"] = "disabled"
    correction_adapter: Literal["openai_chat", "json_http"] = "openai_chat"
    correction_base_url: str = "http://127.0.0.1:8002/v1"
    correction_model: str = ""
    correction_api_key: str = ""
    routing_provider: Literal["local", "remote", "disabled"] = "disabled"
    routing_base_url: str = "http://127.0.0.1:3000/v1"
    routing_model: str = "openjev"
    routing_api_key: str = ""
    text_remote_enabled: bool = False
    text_timeout_seconds: float = Field(3, gt=0, le=30)
    routing_min_probability: float = Field(0.75, gt=0.5, le=1)
    routing_min_margin: float = Field(0.15, ge=0, le=1)
