#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null; then
  echo 'Installez uv (https://docs.astral.sh/uv/) puis relancez cet installateur.' >&2
  exit 1
fi
uv sync --locked
uv sync --project services/gpu-worker --extra ml --python 3.12
PYTHONPATH=services/gpu-worker:packages/contracts .venv/bin/python scripts/prepare_voice_model.py
uv run --with zstandard==0.23.0 python scripts/install_host_llm.py
echo 'Installation terminée. Lancez scripts/start_local_host.sh ; le tableau de bord validera les modèles et CUDA.'
