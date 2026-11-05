"""Local API for LiveApiTest: real app and uvicorn, own SQLite, stub worker. Runs under WSL.

Touches nothing in data/, starts no real worker, no docker, no GPU.
"""
import asyncio
import json
import os
import socket
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

import httpx
import uvicorn
import websockets
from cryptography.fernet import Fernet
from dungeonbot.config import Settings
from dungeonbot.models import Base
from dungeonbot.main import create_app
from dungeonbot import models as m
from dungeonbot_contracts.audio import AudioPacket
from sqlalchemy import select

sys.path.insert(0, "tests")
from conftest import FakeGPU  # noqa: E402

API_PORT, WORKER_PORT, PROXY_PORT = 18190, 18191, 18192
ORIGIN = f"http://localhost:{PROXY_PORT}"
out = Path(sys.argv[1])
work = Path(tempfile.mkdtemp(prefix="dbot-live-"))
packets: list[list[int]] = []
streams = {"hellos": 0, "alignments": 0, "bad": 0}


async def worker(connection):
    async for raw in connection:
        if isinstance(raw, bytes):
            try:
                packet = AudioPacket.decode(raw)
                packets.append([packet.sample_index, packet.sample_count])
            except ValueError:
                streams["bad"] += 1
            continue
        message = json.loads(raw)
        if message["type"] == "hello":
            streams["hellos"] += 1
            await connection.send(json.dumps({"type": "hello_ack", "mode": "demo"}))
        elif message["type"] == "alignment":
            streams["alignments"] += 1
        elif message["type"] == "close":
            await connection.send(json.dumps({"type": "close_ack"}))
            return


async def report(app, session_id):
    while True:
        await asyncio.sleep(1)
        async with app.state.db.sessions() as db:
            rows = (await db.scalars(select(m.SessionEvent).where(
                m.SessionEvent.session_id == session_id,
                m.SessionEvent.type == "audio.gap"))).all()
            events = [row.payload_json if hasattr(row, "payload_json") else {} for row in rows]
        temp = out / "stats.tmp"
        temp.write_text(json.dumps({"packets": packets, **streams, "gaps": events}))
        temp.replace(out / "stats.json")


async def main():
    config = Settings(
        app_mode="demo", database_url=f"sqlite+aiosqlite:///{work}/live.db", public_origin=ORIGIN,
        cookie_secure=False, service_secret="s" * 40, voice_encryption_key=Fernet.generate_key().decode(),
        gpu_url=f"http://127.0.0.1:{WORKER_PORT}", gpu_private_transport="loopback",
        erasure_journal_dir=str(work / "erasure"),
    )
    app = create_app(config, FakeGPU())
    async with app.state.db.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with websockets.serve(worker, "127.0.0.1", WORKER_PORT, max_size=None):
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", API_PORT))
        sock.listen(128)
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
        running = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            await asyncio.sleep(0.05)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{API_PORT}",
                                     headers={"Origin": ORIGIN}) as client:

            async def post(path, **body):
                csrf = client.cookies.get("db_csrf")
                response = await client.post(path, json=body or None,
                                             headers={"X-CSRF-Token": csrf} if csrf else {})
                assert response.status_code < 300, (path, response.status_code, response.text)
                return response.json()

            await post("/api/v1/auth/register", email="mj@example.org", password="Secret-passphrase-123",
                       display_name="MJ")
            campaign = await post("/api/v1/campaigns", name="Essai Android")
            session = await post(f"/api/v1/campaigns/{campaign['id']}/sessions", title="Essai")
            sid = session["id"]
            await post("/api/v1/consents", scope="capture", granted=True)
            state = (await client.get(f"/api/v1/sessions/{sid}")).json()
            device = await post(f"/api/v1/sessions/{sid}/devices", name="Téléphone",
                                participant_ids=[state["own_participant_id"]])
            csrf = client.cookies.get("db_csrf")
            ready = await client.patch(f"/api/v1/sessions/{sid}/devices/{device['id']}",
                                       json={"status": "READY"}, headers={"X-CSRF-Token": csrf})
            assert ready.status_code == 200, ready.text
            await post(f"/api/v1/sessions/{sid}/ready")
            await post(f"/api/v1/sessions/{sid}/start")
            cookie = "; ".join(f"{c.name}={c.value}" for c in client.cookies.jar)
        async with app.state.db.sessions() as db:  # as the tests do: a session that started a while ago
            row = await db.get(m.Session, sid)
            row.started_at = row.started_at - timedelta(seconds=60)
            await db.commit()
        app.state.live_since[sid] -= 60_000
        (out / "live.json").write_text(json.dumps({
            "origin": ORIGIN, "upstreamPort": API_PORT, "proxyPort": PROXY_PORT, "cookie": cookie,
            "session": sid, "device": device["id"],
        }))
        print("ready", flush=True)
        reporter = asyncio.create_task(report(app, sid))
        stop = out / "stop"
        while not stop.exists():
            await asyncio.sleep(0.5)
        reporter.cancel()
        server.should_exit = True
        await asyncio.wait_for(running, 15)


asyncio.run(main())
