FROM ghcr.io/astral-sh/uv:0.10.8@sha256:88234bc9e09c2b2f6d176a3daf411419eb0370d450a08129257410de9cfafd2a AS uv
FROM python:3.12-slim-bookworm@sha256:34386ef0cb081344d7ec1c103ba398e6e9f64e9ab3a1509accc92a4e24a07258
COPY --from=uv /uv /usr/local/bin/uv
# pg_dump/restore must have the same major version as the PostgreSQL service.
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
    && install -d /usr/share/postgresql-common/pgdg \
    && curl -fsS https://www.postgresql.org/media/keys/ACCC4CF8.asc -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
    && printf '%s\n' 'deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt bookworm-pgdg main' > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update && apt-get install -y --no-install-recommends postgresql-client-16 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-cache
COPY apps/api apps/api
COPY packages/contracts packages/contracts
COPY packages/knowledge packages/knowledge
COPY knowledge knowledge
COPY scripts/database_backup.py scripts/manage.py scripts/
COPY deploy/runtime_entry.py deploy/runtime_entry.py
ENV PATH=/app/.venv/bin:/usr/lib/postgresql/16/bin:$PATH PYTHONPATH=apps/api:packages/contracts:packages/knowledge PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN useradd --uid 10001 --no-create-home app && mkdir -p /app/data && chown app /app/data
USER 10001
ENTRYPOINT ["python", "deploy/runtime_entry.py"]
CMD ["api"]
