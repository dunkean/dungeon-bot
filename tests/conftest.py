import os
from collections.abc import AsyncIterator
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from dungeonbot.config import Settings
from dungeonbot.main import create_app
from dungeonbot.models import Base
from sqlalchemy.schema import CreateSchema, DropSchema


class FakeGPU:
    """Explicit test fixture. Never used by a production application factory."""

    ssl_context = None
    available = True

    def __init__(self):
        # Table pipeline recording (tests/test_table_api.py): every call is kept, replies are scriptable.
        self.controls: list[dict] = []
        self.status_calls: list[dict] = []
        self.transcribe_calls: list[dict] = []
        self.control_error: Exception | None = None
        self.status_reply: dict | None = {"pipeline": "table", "session_id": None, "phones": []}
        self.status_error: Exception | None = None
        self.transcript = "Comment fonctionne la concentration ?"
        self.calibration_results: dict[str, dict] = {}

    async def health(self):
        return {"ready": self.available, "mode": "demo", "models": {"asr": "test-fixture"}}

    async def control(self, data):
        self.controls.append(data)
        if self.control_error:
            raise self.control_error
        if data.get("action") == "tuning":
            return {"applied": sorted(data["tuning"]), "reconnect": False}
        if data.get("action") == "calibration":
            op = data["calibration"]
            if op.get("op") == "end_step":
                return self.calibration_results.get(op["step_id"]) or {
                    "ok": True, "speech_s": 12.5, "best_stream_id": "phone-1", "snr_db": 24.0,
                    "gains_db": {"phone-1": 0.0, "phone-2": -9.0}, "voiceprint": True, "reason": None}
            return {"ok": True}
        return {"flushed": True}

    async def table_status(self, session_id, trace=False):
        self.status_calls.append({"session_id": session_id, "trace": trace})
        if self.status_error:
            raise self.status_error
        return {**self.status_reply, "session_id": session_id, **({"trace": {"ticks": []}} if trace else {})}

    async def transcribe(self, pcm, session_id=None):
        self.transcribe_calls.append({"bytes": len(pcm), "session_id": session_id})
        return {"text": self.transcript, "model_id": "test-fixture", "queue_ms": 1, "run_ms": 2,
                "audio_s": len(pcm) / 32000}

    async def knowledge(self, data):
        first = data["citations"][0]
        return {"answer": first["excerpt"], "source_ids": [first["id"]], "method": "extractive", "model": None}

    async def enroll(self, pcm, person_id):
        return {
            "accepted": True,
            "speech_seconds": len(pcm) / 32000,
            "embeddings": [[1.0, 0.0], [0.99, 0.01]],
            "model_id": "test-fixture",
            "quality": {"mode": "demo", "snr_estimate": 30},
            "mode": "demo",
        }

    async def close(self):
        pass


@pytest.fixture
async def app(tmp_path):
    config = Settings(
        app_mode="test",
        database_url=(os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/test.db"),
        public_origin="http://test",
        cookie_secure=False,
        service_secret="s" * 40,
        voice_encryption_key=Fernet.generate_key().decode(),
        gpu_url="http://127.0.0.1:8091",
        gpu_private_transport="loopback",
        erasure_journal_dir=str(tmp_path / "erasure-journal"),
    )
    app = create_app(config, FakeGPU())
    schema = "test_" + uuid4().hex if config.database_url.startswith("postgresql") else None
    if schema:
        async with app.state.db.engine.begin() as connection:
            await connection.execute(CreateSchema(schema))
        app.state.db.engine = app.state.db.engine.execution_options(schema_translate_map={None: schema})
        app.state.db.sessions.configure(bind=app.state.db.engine)
    async with app.state.db.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    app.state.test_schema = schema
    yield app
    if schema:
        async with app.state.db.engine.begin() as connection:
            await connection.execute(DropSchema(schema, cascade=True))
    await app.state.db.engine.dispose()


class Browser(httpx.AsyncClient):
    async def request(self, method, url, **kwargs):
        headers = {"Origin": "http://test", **(kwargs.pop("headers", None) or {})}
        if self.cookies.get("db_csrf") and "X-CSRF-Token" not in headers:
            headers["X-CSRF-Token"] = self.cookies["db_csrf"]
        return await super().request(method, url, headers=headers, **kwargs)


@pytest.fixture
async def client(app) -> AsyncIterator[Browser]:
    async with Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def register(client, email="mj@example.org", name="MJ"):
    response = await client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": "Secret-passphrase-123", "display_name": name},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def lobby(client):
    await register(client)
    campaign = await client.post("/api/v1/campaigns", json={"name": "Les brumes d'Astral"})
    assert campaign.status_code == 201, campaign.text
    session = await client.post(
        f"/api/v1/campaigns/{campaign.json()['id']}/sessions", json={"title": "La porte oubliée"}
    )
    assert session.status_code == 201, session.text
    return campaign.json()["id"], session.json()["id"]


async def prepare(client, session_id):
    assert (
        await client.post("/api/v1/consents", json={"scope": "capture", "granted": True})
    ).status_code == 200
    state = (await client.get(f"/api/v1/sessions/{session_id}")).json()
    device = await client.post(
        f"/api/v1/sessions/{session_id}/devices",
        json={"name": "Téléphone MJ", "participant_ids": [state["own_participant_id"]]},
    )
    assert device.status_code == 201, device.text
    device_id = device.json()["id"]
    ready = await client.patch(f"/api/v1/sessions/{session_id}/devices/{device_id}", json={"status": "READY"})
    assert ready.status_code == 200, ready.text
    assert (await client.post(f"/api/v1/sessions/{session_id}/ready")).status_code == 200
    return device_id
