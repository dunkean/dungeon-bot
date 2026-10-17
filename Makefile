SHELL := /bin/bash
PYTHONPATH := apps/api:packages/contracts:packages/knowledge:services/gpu-worker:services/text-processing
export PYTHONPATH

.PHONY: setup api worker web text-correction text-routing test check contracts fixture multimic-fixtures gpu-install qwen-install deploy-check
.PHONY: host host-install host-e2e knowledge-import dd5-demo dd5-check
knowledge-import:
	uv run python scripts/fetch_srd_2024.py

.PHONY: knowledge-import-2014 knowledge-check
knowledge-import-2014:
	uv run python scripts/fetch_srd.py
knowledge-check:
	uv run python scripts/fetch_srd_2024.py --offline
dd5-demo:
	uv run python scripts/run_dd5_demo.py
dd5-check:
	uv run python scripts/run_dd5_demo.py --verify
host:
	bash scripts/start_local_host.sh
host-install:
	bash scripts/install_local_host.sh
host-e2e:
	uv run python scripts/run_host_e2e.py
setup:
	uv sync
	uv run python scripts/setup_local.py --mode demo
	uv run alembic -c apps/api/alembic.ini upgrade head
	cd apps/web && npm ci
api:
	uv run uvicorn dungeonbot.main:app_factory --factory --host 127.0.0.1 --port 8090 --no-access-log
worker:
	uv run uvicorn dungeonbot_worker.main:app_factory --factory --host 127.0.0.1 --port 8091 --no-access-log
web:
	cd apps/web && npm run dev
text-correction:
	uv run uvicorn dungeonbot_text.apps:correction_app_factory --factory --host 127.0.0.1 --port 8003 --no-access-log
text-routing:
	uv run uvicorn dungeonbot_text.apps:routing_app_factory --factory --host 127.0.0.1 --port 8004 --no-access-log
test:
	uv run pytest -q
	cd apps/web && npm test
check:
	uv run ruff check apps/api packages/contracts packages/knowledge services/gpu-worker services/qwen-asr services/text-processing services/local-host deploy scripts tests
	uv run mypy apps/api/dungeonbot packages/contracts/dungeonbot_contracts packages/knowledge/dungeonbot_knowledge
	uv run python scripts/generate_contracts.py --check
	cd apps/web && npm run typecheck && npm run build
contracts:
	uv run python scripts/generate_contracts.py
fixture:
	uv run python scripts/generate_fixture.py
multimic-fixtures:
	uv run python scripts/generate_multimic_fixtures.py
gpu-install:
	uv sync --project services/gpu-worker --extra ml --python 3.12
	uv sync --project services/voxtral --python 3.12
	uv run python scripts/prepare_voice_model.py
qwen-install:
	uv sync --project services/qwen-asr --locked --python 3.12
deploy-check:
	uv run python scripts/check_deploy.py
	uv run python scripts/validate_caddy.py
