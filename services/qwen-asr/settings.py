"""Isolated runtime limits, validated before loading GPU weights."""
import os

from pydantic import BaseModel, ConfigDict, Field


class RuntimeSettings(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    service_secret: str = Field(min_length=32)
    asr_model: str = "Qwen/Qwen3-ASR-0.6B"
    gpu_memory_utilization: float = Field(0.45, ge=0.05, le=0.9)
    max_model_len: int = Field(4096, ge=512, le=32768)
    max_num_seqs: int = Field(2, ge=1, le=12)
    max_streams: int = Field(12, ge=1, le=12)
    enforce_eager: bool = True

    @classmethod
    def environment(cls):
        fields = {"service_secret": "SERVICE_SECRET", "asr_model": "QWEN_MODEL",
                  "gpu_memory_utilization": "QWEN_GPU_MEMORY_UTILIZATION", "max_model_len": "QWEN_MAX_MODEL_LEN",
                  "max_num_seqs": "QWEN_MAX_NUM_SEQS", "max_streams": "QWEN_MAX_STREAMS", "enforce_eager": "QWEN_ENFORCE_EAGER"}
        return cls.model_validate({key: os.environ[env] for key, env in fields.items() if env in os.environ})
