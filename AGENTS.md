# Repository Guidelines

## Project Structure & Module Organization

- `apps/api/dungeonbot/`: FastAPI backend; database migrations live in `apps/api/migrations/`.
- `apps/web/`: React/TypeScript frontend, with source in `src/`, static assets in `public/`, and Playwright scenarios in `e2e/`.
- `packages/contracts/` and `packages/knowledge/`: shared schemas and document retrieval code.
- `services/`: GPU worker, local host, text processing, and isolated Qwen/Voxtral runtimes.
- `tests/`: Python tests; `fixtures/`, `knowledge/`, and `examples/` hold reference inputs and demonstrations.
- `scripts/`, `deploy/`, and `docs/`: tooling, deployment, and guides.

## Build, Test, and Development Commands

Use Python 3.12, `uv`, and Node >=22.21. Make targets require Bash; use a compatible shell or WSL on Windows.

- `make setup`: install dependencies, prepare demo configuration, and apply migrations.
- `make api`, `make worker`, `make web`: start each service in a separate terminal; open `http://localhost:5173`.
- `make test`: run Python tests and frontend unit tests.
- `make check`: run Ruff, mypy, contract checks, TypeScript checking, and build.
- `make contracts`: regenerate frontend contracts after shared-schema changes.
- From `apps/web/`, run `npm run lint` for Prettier checks and `npm run build` for a production build.

## Coding Style & Naming Conventions

Use four-space Python indentation, snake_case functions/modules, and PascalCase classes. Ruff targets Python 3.12, checks imports, and configures a 110-character line length. Add type annotations for new interfaces.

Follow Prettier's two-space TypeScript formatting. Use PascalCase React component files and camelCase functions/hooks. Keep user-facing interface text French and generated contracts synchronized.

## Testing Guidelines

Use pytest/pytest-asyncio with `tests/test_*.py`, Vitest with `src/*.test.ts`, and Playwright under `apps/web/e2e/`. Run focused tests with `uv run pytest tests/test_api.py -q`.

Python tests default to SQLite; set `TEST_DATABASE_URL` to a dedicated PostgreSQL database for integration checks. For browser tests, prepare `make fixture`, start the demo services, then run `npm run e2e` from `apps/web/`. No numeric coverage threshold is configured; cover changed behavior and regressions. Demo fixtures do not establish real-model accuracy.

## Commit & Pull Request Guidelines

Use imperative, descriptive subjects, matching recent history: “Isolate CI benchmark accounts and database from browser scenarios.” Keep commits focused.

PRs should explain behavior changes, link relevant issues, report validation and limitations, and include screenshots for UI changes. Run `make test`, `make check`, and frontend lint before review.

## Security & Configuration Tips

Keep secrets, audio, voice profiles, and models out of Git. Preserve capture consent and demo labeling. Isolate inference environments; keep workers/databases private. Consult `docs/LOCAL_RUN.md` and `docs/PRIVACY.md` for runtime and retention changes.
