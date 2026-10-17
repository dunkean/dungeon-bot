#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH=services/local-host
exec .venv/bin/python -m dungeonbot_host.main "$@"
