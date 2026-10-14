FROM ghcr.io/astral-sh/uv:0.10.8@sha256:88234bc9e09c2b2f6d176a3daf411419eb0370d450a08129257410de9cfafd2a AS uv
FROM python:3.12-slim-bookworm@sha256:34386ef0cb081344d7ec1c103ba398e6e9f64e9ab3a1509accc92a4e24a07258 AS demo
COPY --from=uv /uv /usr/local/bin/uv
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 libsndfile1 ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY services/gpu-worker/pyproject.toml services/gpu-worker/uv.lock services/gpu-worker/
RUN uv sync --project services/gpu-worker --locked --no-dev --no-cache
COPY services/gpu-worker/dungeonbot_worker services/gpu-worker/dungeonbot_worker
COPY packages/contracts packages/contracts
COPY scripts/prepare_voice_model.py scripts/prepare_voice_model.py
COPY scripts/gpu_asr_smoke.py scripts/gpu_pipeline_smoke.py scripts/llm_smoke.py scripts/
COPY deploy/runtime_entry.py deploy/runtime_entry.py
ENV PATH=/app/services/gpu-worker/.venv/bin:$PATH PYTHONPATH=services/gpu-worker:packages/contracts PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HF_HOME=/app/model-cache HOME=/app/model-cache TORCHINDUCTOR_CACHE_DIR=/tmp/torchinductor TRITON_CACHE_DIR=/tmp/triton VLLM_NO_USAGE_STATS=1 DO_NOT_TRACK=1
RUN useradd --uid 10001 --no-create-home app && mkdir -p data model-cache models && chown -R app data model-cache models
USER 10001
ENTRYPOINT ["python", "deploy/runtime_entry.py"]
CMD ["worker"]
FROM demo AS worker
USER root
RUN uv sync --project services/gpu-worker --locked --extra ml --no-dev --no-cache
USER 10001
