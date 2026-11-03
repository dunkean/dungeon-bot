#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
# Multi-phone "table" pipeline (docs/TABLE_PIPELINE.md), on by default for the worker started here:
#   DUNGEONBOT_TABLE=off            legacy per-phone pipeline only (the lobby can also pick
#                                   "Secours (ancien mode)" live from the console)
#   DUNGEONBOT_TABLE=on             also make the table the default in --demo (mock Whisper)
#   TABLE_ASR_MODEL=large-v3-turbo  startup Whisper (large-v3 | medium | small); reloaded live from the lobby tuning
#   TABLE_ASR_COMPUTE_TYPE=float16  or int8_float16 (less VRAM)
#   TABLE_ASR_CONCURRENCY=2         parallel Whisper jobs on the GPU (1 = quieter)
#   TABLE_IDLE_CLOSE_SECONDS=90     a table whose phones all left is kept this long (reconnections)
#   MAX_TABLE_SESSIONS=4, TRANSCRIBE_MAX_SECONDS=30 (push-to-talk rules questions)
export PYTHONPATH=services/local-host
exec .venv/bin/python -m dungeonbot_host.main "$@"
