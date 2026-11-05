# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

@AGENTS.md

DungeonBot transcribes French tabletop RPG sessions live: phones capture audio, a GPU worker transcribes and attributes speech, and a web app shows the chronicle plus rules, lore and GM tools. Project docs are in French; code and comments are in English.

## Toolchain on this checkout

The repo lives on Windows, but the toolchain is split between WSL and Windows:

- **Python runs in WSL** (distro `Ubuntu`, path `/path/to/dungeon-bot`). `.venv` is a Linux venv, and `make` and `uv` exist only there.
- **npm runs on Windows.** `apps/web/node_modules` holds Windows binaries, so `npm test` in WSL fails with `Cannot find native binding` (rolldown). WSL's node (22.17) is also below the required >=22.21.
- `make test` and `make check` therefore fail at their web step in WSL. Run the Python and web halves separately.
- `make setup` ends with `npm ci`; running it from WSL would reinstall `node_modules` for Linux.
- `.env` and `.env.gpu` do not exist yet. `make setup` generates them; the tests do not need them.

```powershell
# Python, from PowerShell
wsl.exe -- bash -lc 'cd /path/to/dungeon-bot && uv run pytest tests/test_api.py -q'
wsl.exe -- bash -lc 'cd /path/to/dungeon-bot && uv run pytest tests/test_table_engine.py::test_partials_skip_while_running -q'

# Web, from apps/web on Windows
npm test
npx vitest run src/audio.test.ts
npm run typecheck
```

pytest sets its own `pythonpath`. Anything else run outside `make` (alembic, uvicorn, scripts) needs the `PYTHONPATH` exported at the top of the `Makefile`.

### Lint baseline (2026-11-05)

Compare against this baseline rather than fixing unrelated code:

- `ruff` reports 17 existing errors, some in `scripts/` and `tests/`. `make check` stops there, so run mypy and `scripts/generate_contracts.py --check` directly.
- `npm run lint` reports 50 files on Windows, but most are CRLF noise from `core.autocrlf=true`. `npx prettier --check --end-of-line auto src public/audio vite.config.ts playwright.config.ts e2e` shows the 12 real ones.
- `knowledge/systems/**` is vendored with `-text` because its hashes cover the exact bytes. Never reformat it; `make knowledge-check` verifies it offline.

## Architecture

Three tiers, each with its own configuration and dependencies. The docs call the API tier "the VM".

| Tier | Code | Config | Port |
|---|---|---|---|
| Web | `apps/web` | Vite proxies only `/api` and `/ws` | 5173 |
| API | `apps/api/dungeonbot` (`main.py:create_app`) | `.env` | 8090 |
| Worker | `services/gpu-worker/dungeonbot_worker` | `.env.gpu` | 8091 |

The root venv has no ML dependencies. Real inference uses separate venvs with their own lockfiles: `services/gpu-worker/.venv`, `services/voxtral/.venv` and `services/qwen-asr/.venv`. Keep them isolated, because Qwen and Nemotron need conflicting Transformers versions.

### Audio in, events out

1. The browser sends PCM16 16 kHz over `/ws/v1/sessions/{id}/audio` (`realtime.py`).
2. The API relays it to the worker's `/internal/audio`, either directly or through `HostBroker` (`host_transport.py`). The broker multiplexes streams over the outgoing `/ws/v1/local-host` connection opened by `services/local-host`, so a provider's PC needs no inbound port.
3. The worker (`pipeline.py`) runs one of two pipelines, then spools events encrypted on disk (`events.py`) until the API acknowledges them.
4. `POST /internal/worker-events` calls `ingest_worker` (`domain.py`), which writes through `append_event`. Clients read the result from `/ws/v1/sessions/{id}/events`.

`append_event` locks the session, allocates the per-session `seq`, dedupes on the idempotency key and writes the outbox row, so ledger writes must go through it. Worker delivery retries, so ingestion must stay idempotent and must respect erasure tombstones (`was_erased`).

### Two worker pipelines

- **Legacy**: per-phone ASR and diarization, fused afterwards (`fusion.py`).
- **Table** (`table/`, `curation.py`): cheap signals on every phone, ASR only on the best phones, then batched LLM curation. `docs/TABLE_PIPELINE.md` is its spec and interface contract.

The first hello of a session picks the pipeline from `tuning.pipeline_mode`. The worker default is `legacy`; the local host sets `table` unless it runs in demo mode or the table is disabled. Tuning is defined by `TableTuning` in `packages/contracts/dungeonbot_contracts/table_tuning.py`.

Rules for table code:

- `table/*` may use numpy but not scipy, because the test venv lacks it.
- Never log audio, transcripts or embeddings.
- Keep buffers bounded, and make erase/revoke purge them.
- Only `table/archive.py` may write audio to disk. It is opt-in (`TABLE_ARCHIVE_DIR` plus `archive_enabled`), shows participants a notice, and must never write embeddings. Erasing a person deletes every archive containing them.

### State and persistence

- Tests build the schema with `Base.metadata.create_all`, so a model change with no migration still passes them. Add an Alembic migration by hand to the linear chain in `apps/api/migrations/versions/`.
- Seats, tuning, game context and plugin flags live in `Session.settings_json`, not in columns, so they need no migration.
- The API assumes a single process: the broker, rate limiter and calibration rounds live in `app.state`.

### Consent

The owner collects consent on signed paper for table-link lobbies, which overrides the capture-consent guideline in AGENTS.md there: no consent screens, and scopes are recorded as `Consent` rows with `method="paper"`. The consent checks stay in the code, and the recording notice, export and erasure stay in the product.

### Modes and the request perimeter

- `APP_MODE` is `production`, `demo` or `test`. Demo output is synthetic and labeled `[DÉMO]`. There is no automatic fallback to demo, and a production API rejects a demo worker (`worker_compatible`).
- API mutations require `Origin` to equal `PUBLIC_ORIGIN`, so open `http://localhost:5173`, not `127.0.0.1`. After login they also need the `db_csrf` cookie copied into `X-CSRF-Token`.
- Bodies on `/api` and `/internal` are capped at 2 MB. `/internal/*` uses a `SERVICE_SECRET` bearer token.
- Invitation and table-link secrets stay in the URL fragment (`/j#code`, `/t#...`) to keep them out of HTTP logs.

### Shared contracts

Pydantic models in `packages/contracts` are the source of truth. `make contracts` regenerates `schemas.json` and `generated.ts`; the exported models are listed in `scripts/generate_contracts.py`.

### Plugins

Optional features share one contract on both sides, described in `docs/PLUGINS.md`.

- Server: `plugin_registry.py`, `builtin_plugins.py`, and the `dungeonbot.plugins` entry point.
- Web: `src/plugins/*.tsx`, discovered with `import.meta.glob`.
- A `transcript_hook` must not commit; the core wraps it in a savepoint.
- Routes attached to a session must take `{session_id}` so the activation guard applies.

### Frontend

`apps/web/src/main.tsx` (about 2,500 lines) holds routing by `location.pathname`; there is no router library. `LobbyChat.tsx` is the default table screen (pure logic in `lobbyChatLogic.ts`) and `TableConsole.tsx` the GM admin console.

### Android app

`apps/android` is a WebView of the site plus native capture: `MicService` is a foreground service that keeps the mic open with the screen off, and the `protocol` module speaks the audio WebSocket itself, so it never depends on page JS once started. `Microphone` in `audio.ts` delegates to `window.DungeonBotAndroid` when present. Any change to the audio protocol in `realtime.py` must be matched in both `audio.ts` and `protocol/AudioStream.kt`. Build on Windows with `JAVA_HOME` set to the JDK 17 install; see `apps/android/README.md`. The APK at `apps/web/public/app/dungeonbot.apk` is gitignored, so deployment must copy it separately.

## Testing notes

- `tests/conftest.py` injects `FakeGPU` through `create_app(config, FakeGPU())`. Its `client` fixture adds `Origin` and CSRF headers, and `register`, `lobby` and `prepare` build the usual session state.
- With `TEST_DATABASE_URL` set, each test gets its own PostgreSQL schema. CI runs the suite on both PostgreSQL and SQLite.
- Do not edit frontend files during Playwright runs: Vite reloads the app and resets capture.
- `scripts/replay_table.py` evaluates the table pipeline offline. It runs under `services/gpu-worker/.venv` and uses simulated tables in `~/dbeval`, outside the repo. Start with `--asr mock`.
- Get the user's go-ahead before real GPU runs. Check `nvidia-smi` first, and never stop other applications to free VRAM.

## Where to look

- `DungeonBot_Specifications_Techniques.md`: full specification.
- `docs/IMPLEMENTATION_STATUS.md` and `docs/ACCEPTANCE_AUDIT.md`: what is delivered and what is still unvalidated.
- `docs/LOCAL_HOST.md` and `docs/LOBBY_ROLES.md`: the provider PC and the GM, compute provider and player roles.
- `docs/LOCAL_RUN.md`: running with real models.
