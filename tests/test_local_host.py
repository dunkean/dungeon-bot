import asyncio
import json
import socket
from contextlib import asynccontextmanager
from datetime import timedelta
from time import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import numpy as np
import pytest
import uvicorn
import websockets
from conftest import Browser, lobby, prepare
from cryptography.fernet import Fernet
from dungeonbot import models as m
from dungeonbot.host_transport import HostPeer
from dungeonbot.local_hosts import host_event
from dungeonbot.security import now
from dungeonbot_contracts.audio import AudioPacket
from dungeonbot_host.bridge import Bridge
from dungeonbot_host.main import create_app as host_app
from dungeonbot_host.main import discard_crash_spool, pairing_destination, worker_environment
from dungeonbot_worker.assistant import AssistantInput, assist
from dungeonbot_worker.classification import Classifier
from dungeonbot_worker.config import WorkerSettings
from dungeonbot_worker.main import create_app as worker_app
from sqlalchemy import select


async def until(predicate, timeout=5):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


@asynccontextmanager
async def serving(app, *, lifespan="off", port=0):
    sock = socket.socket()
    sock.bind(("127.0.0.1", port))
    sock.listen(128)
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, lifespan=lifespan, log_level="error"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        await until(lambda: server.started)
        yield port
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 8)


async def claim(client, session_id):
    response = await client.post(f"/api/v1/sessions/{session_id}/local-host")
    assert response.status_code == 201, response.text
    token = response.json()["pairing_url"].split("#")[1]
    response = await client.post("/api/v1/local-host/claim", json={"pairing_token": token})
    assert response.status_code == 200, response.text
    return token, response.json()["credential"]


async def test_host_pairing_single_use_expiry_csrf_and_manager_rights(app, client):
    _, session_id = await lobby(client)
    path = f"/api/v1/sessions/{session_id}/local-host"
    assert (await client.post(path, headers={"X-CSRF-Token": "wrong"})).status_code == 403
    assert (await client.post(path, headers={"Origin": "http://other"})).status_code == 403
    async with Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") as stranger:
        assert (await stranger.post(path)).status_code == 401
    token, credential = await claim(client, session_id)
    assert (await client.post("/api/v1/local-host/claim", json={"pairing_token": token})).status_code == 401
    health = (await client.get(f"/api/v1/sessions/{session_id}/compute")).json()
    assert health["compute_mode"] == "local_host" and not health["ready"]
    # Editing privacy settings must never switch the bound lobby back to a server worker.
    await client.patch(f"/api/v1/sessions/{session_id}", json={"settings": {"retain_audio": False}})
    assert (await client.get(f"/api/v1/sessions/{session_id}/compute")).json()["compute_mode"] == "local_host"
    await prepare(client, session_id)
    assert (await client.post(f"/api/v1/sessions/{session_id}/start")).status_code == 503
    assert (await client.delete(path)).status_code == 204
    async with app.state.db.sessions() as db:
        lease = await db.scalar(select(m.LocalHost).where(m.LocalHost.session_id == session_id))
        assert lease.credential_hash is None and credential != lease.pairing_hash
    response = await client.post(path)
    token = response.json()["pairing_url"].split("#")[1]
    async with app.state.db.sessions() as db:
        lease = await db.scalar(select(m.LocalHost).where(m.LocalHost.session_id == session_id))
        lease.pairing_expires_at = now() - timedelta(seconds=1)
        await db.commit()
    assert (await client.post("/api/v1/local-host/claim", json={"pairing_token": token})).status_code == 401


async def test_scoped_host_cannot_publish_in_another_lobby(app, client):
    campaign_id, session_id = await lobby(client)
    other = (await client.post(f"/api/v1/campaigns/{campaign_id}/sessions", json={"title": "Autre"})).json()["id"]
    await claim(client, session_id)
    async with app.state.db.sessions() as db:
        lease = await db.scalar(select(m.LocalHost).where(m.LocalHost.session_id == session_id))
        peer = HostPeer(None, lease.id, session_id)
    with pytest.raises(ValueError, match="outside"):
        await host_event(app, peer, {"schema_version": 1, "session_id": other, "event_type": "audio.gap",
                                     "revision": 1, "idempotency_key": "cross-lobby", "metadata": {}})


async def test_real_sockets_pcm_event_ack_reconnect_and_revocation(app, client, tmp_path):
    _, session_id = await lobby(client)
    device_id = await prepare(client, session_id)
    _, credential = await claim(client, session_id)
    app.state.config.server_worker_enabled = False
    # Demo inference uses real transport and event persistence, never a GPU evidence claim.
    worker = worker_app(WorkerSettings(
        _env_file=None, app_mode="demo", service_secret="local-worker-secret", worker_event_key=Fernet.generate_key().decode(),
        event_spool_dir=str(tmp_path / "spool"), vm_url="http://127.0.0.1:1", vm_private_transport="local_host",
        asr_backend="mock", diar_backend="mock", embedding_backend="mock", llm_provider="disabled",
                table_enabled=False,  # this test covers the legacy per-phone transport (partials from mock ASR)
            ))
    async with serving(app) as api_port, serving(worker, lifespan="on") as worker_port:
        bridge = Bridge(f"http://127.0.0.1:{worker_port}", "local-worker-secret", demo=True)
        host_port_sock = socket.socket()
        host_port_sock.bind(("127.0.0.1", 0))
        local_port = host_port_sock.getsockname()[1]
        host_port_sock.close()
        host = host_app(bridge, port=local_port)
        async with serving(host, port=local_port):
            await worker.state.delivery.http.aclose()
            worker.state.delivery.http = httpx.AsyncClient(base_url=f"http://127.0.0.1:{local_port}",
                                                         headers={"Authorization": "Bearer local-worker-secret"}, trust_env=False)
            bridge.site, bridge.credential, bridge.session_id = f"http://127.0.0.1:{api_port}", credential, session_id
            bridge.task = asyncio.create_task(bridge.connect())
            try:
                await until(lambda: session_id in app.state.hosts.peers and app.state.hosts.peers[session_id].health.get("ready"))
                assert (await client.post(f"/api/v1/sessions/{session_id}/start")).status_code == 200
                # Another process cannot take over the authenticated connection.
                with pytest.raises(websockets.InvalidStatus):
                    async with websockets.connect(bridge.site.replace("http://", "ws://") + "/ws/v1/local-host",
                                                  additional_headers={"Authorization": "Bearer " + credential}):
                        pass
                ticket = (await client.post(f"/api/v1/sessions/{session_id}/tickets",
                                            json={"purpose": "audio", "device_id": device_id})).json()["ticket"]
                async with websockets.connect(f"ws://127.0.0.1:{api_port}/ws/v1/sessions/{session_id}/audio?ticket={ticket}",
                                              origin="http://test") as audio:
                    assert json.loads(await audio.recv())["type"] == "hello"
                    for i in range(3):
                        await audio.send(json.dumps({"type": "sync", "id": str(i), "client_send": time() * 1000}))
                        await audio.recv()
                        await audio.send(json.dumps({"type": "sync_result", "id": str(i), "client_recv": time() * 1000}))
                        assert json.loads(await audio.recv())["type"] == "sync_ack"
                    await audio.send(json.dumps({"type": "start", "client_time": time() * 1000, "sample_index": 0}))
                    assert json.loads(await audio.recv())["type"] == "start_ack"
                    await audio.send(AudioPacket(0, 0, b"\0" * 640).encode())
                    await until(lambda: worker.state.engine.frames == 1)
                    assert json.loads(await audio.recv())["type"] == "connected"
                    # Worker callback traverses local HTTP -> outgoing WS -> DB -> WS ACK -> local HTTP.
                    await worker.state.delivery.publish(worker.state.engine.event(session_id, "audio.gap", metadata={"reason": "host-test"}))
                    await worker.state.delivery.drain(5)
                    events = (await client.get(f"/api/v1/sessions/{session_id}/events")).json()
                    assert worker.state.delivery.acknowledged == 1, (bridge.status, worker.state.delivery.discarded)
                    assert any(e["event_type"] == "audio.gap" and e["payload"].get("metadata", {}).get("reason") == "host-test" for e in events), events
                    # A real PCM speech-shaped signal also traverses VAD/diarization
                    # and the explicitly synthetic ASR fixture over the host tunnel.
                    samples = (np.sin(np.arange(320) * 2 * np.pi * 220 / 16000) * 5000).astype("<i2").tobytes()
                    for sequence in range(1, 36):
                        await audio.send(AudioPacket(sequence, sequence * 320, samples).encode())
                        await asyncio.sleep(0.02)
                    await worker.state.delivery.drain(5)
                    events = (await client.get(f"/api/v1/sessions/{session_id}/events")).json()
                    assert any(e["event_type"] == "utterance.partial" for e in events)
                    before_withdrawal = worker.state.engine.frames
                    # Consent removal still gates an already-open audio connection.
                    await client.post("/api/v1/consents", json={"scope": "capture", "granted": False})
                    await asyncio.sleep(0.55)
                    await audio.send(AudioPacket(36, 36 * 320, b"\0" * 640).encode())
                    await asyncio.sleep(0.1)
                    assert worker.state.engine.frames == before_withdrawal
                worker.state.delivery.healthy = False
                await bridge.stop()
                await until(lambda: session_id not in app.state.hosts.peers)
                assert not worker.state.engine.streams
                assert not worker.state.delivery.pending
                assert session_id not in worker.state.delivery.erased_sessions
                assert worker.state.delivery.healthy
                # Reconnection uses the same scoped credential, with a fresh consent-checked stream later.
                bridge.task = asyncio.create_task(bridge.connect())
                await until(lambda: session_id in app.state.hosts.peers and app.state.hosts.peers[session_id].health.get("ready"))
                await client.delete(f"/api/v1/sessions/{session_id}/local-host")
                await until(lambda: session_id not in app.state.hosts.peers)
                assert not (await client.get(f"/api/v1/sessions/{session_id}/compute")).json()["ready"]
            finally:
                await bridge.close()


async def test_local_dashboard_rejects_cross_origin_and_worker_spoofing():
    bridge = Bridge("http://127.0.0.1:1", "private", demo=True)
    app = host_app(bridge)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8095") as client:
            assert (await client.get("/", headers={"Host": "evil.example"})).status_code == 403
            state = (await client.get("/status")).json()
            assert (await client.post("/disconnect", headers={"Origin": "https://evil.example", "X-Host-CSRF": state["csrf"]})).status_code == 403
            assert (await client.post("/internal/worker-events", json={})).status_code == 401
            assert (await client.post("/disconnect", headers={"Origin": "http://127.0.0.1:8095", "X-Host-CSRF": state["csrf"]})).status_code == 200
    finally:
        await bridge.close()


def test_host_configuration_forces_local_inference_and_secure_pairing(tmp_path):
    env = worker_environment(tmp_path, tmp_path, {"secret": "s", "key": "k"}, 8095)
    assert env["REMOTE_LLM_ENABLED"] == "false"
    assert env["LLM_BASE_URL"].startswith("http://127.0.0.1")
    assert env["VM_PRIVATE_TRANSPORT"] == "local_host"
    with pytest.raises(ValueError):
        pairing_destination("http://public.example/host-pair#" + "s" * 43)
    with pytest.raises(ValueError):
        pairing_destination("https://user:pass@site.example/host-pair#" + "s" * 43)
    assert pairing_destination("http://localhost:5173/host-pair#" + "s" * 43, demo=True)[0] == "http://localhost:5173"
    with pytest.raises(ValueError):
        WorkerSettings(_env_file=None, app_mode="demo", vm_private_transport="local_host", vm_url="http://evil.example")


def test_restart_discards_only_abandoned_host_spool(tmp_path):
    spool = tmp_path / "events"
    spool.mkdir()
    (spool / "old.event").write_bytes(b"encrypted-old-session")
    (spool / "partial.tmp").write_bytes(b"incomplete")
    (tmp_path / "worker.json").write_text("secret-config")
    discard_crash_spool(tmp_path)
    assert not list(spool.iterdir())
    assert (tmp_path / "worker.json").read_text() == "secret-config"


async def test_audio_burst_drops_frames_without_cutting_the_site_link():
    bridge = Bridge("http://127.0.0.1:1", "secret")
    bridge.queues["phone"] = asyncio.Queue(maxsize=2)
    try:
        for frame in (b"one", b"two", b"three"):
            bridge.enqueue("phone", frame)
        assert bridge.dropped_frames == 1
        assert list(bridge.queues["phone"]._queue) == [b"one", b"two"]
        bridge.enqueue("phone", '{"type": "alignment"}')  # control is never lost to audio
        assert list(bridge.queues["phone"]._queue) == [b"two", '{"type": "alignment"}']
        assert bridge.dropped_frames == 2
    finally:
        await bridge.http.aclose()


async def test_mock_worker_cannot_pass_production_host_preflight():
    bridge = Bridge("http://127.0.0.1:1", "secret")
    await bridge.http.aclose()
    bridge.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
        "ready": True, "mode": "production", "models": {"asr": "DEMO", "diarization": "real", "embedding": "real", "vad": "real"},
        "hardware": {"cuda_available": False}, "classification": {"provider": "remote", "available": True},
        "remote_llm": {"enabled": True},
    })), base_url="http://127.0.0.1:1")
    try:
        health = await bridge.health()
        assert not health["ready"]
        assert not health["checks"]["gpu"] and not health["checks"]["llm"] and not health["checks"]["inference_locale"]
    finally:
        await bridge.close()


async def test_assistant_uses_corrected_final_text_and_rechecks_privacy(app, client):
    _, session_id = await lobby(client)
    await claim(client, session_id)
    async with app.state.db.sessions() as db:
        final = m.Utterance(session_id=session_id, start_ms=0, end_ms=100, status="HUMAN_CORRECTED", text="Une clé de cuivre.", raw_text="clé de cuit vre")
        db.add_all([final, m.Utterance(session_id=session_id, start_ms=100, end_ms=200, status="PARTIAL", text="Partiel à exclure")])
        await db.commit()
        final_id = final.id
    captured = []

    class Peer:
        closed = False
        last_seen = float("inf")
        async def rpc(self, operation, payload):
            captured.append(payload)
            return {"answer": "Une clé de cuivre a été trouvée.", "sources": [final_id], "model": "local-test"}

    app.state.hosts.peers[session_id] = Peer()
    response = await client.post(f"/api/v1/sessions/{session_id}/assistant", json={"question": "Résume"})
    assert response.status_code == 200, response.text
    assert captured[0]["excerpts"] == [{"id": final_id, "text": "Une clé de cuivre."}]
    assert response.json()["context_count"] == 1
    from dungeonbot.domain import append_event

    class ErasingPeer(Peer):
        async def rpc(self, operation, payload):
            async with app.state.db.sessions() as db:
                await append_event(db, session_id, "privacy.erased", {}, "erase-during-assistant")
                await db.commit()
            return await super().rpc(operation, payload)

    app.state.hosts.peers[session_id] = ErasingPeer()
    assert (await client.post(f"/api/v1/sessions/{session_id}/assistant", json={"question": "Résume"})).status_code == 409
    app.state.hosts.peers.clear()


async def test_assistant_validates_local_destination_and_source_ids():
    config = WorkerSettings(_env_file=None, app_mode="test", asr_backend="faster_whisper", llm_provider="local")
    classifier = Classifier(config)
    await classifier.http.aclose()
    excerpt_id, invented_id = str(uuid4()), str(uuid4())
    requests = []
    def answer(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"answer": "Une clé.", "sources": [invented_id]})}}]})
    classifier.http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    engine = SimpleNamespace(config=config, classifier=classifier)
    question = AssistantInput(question="Résume", excerpts=[{"id": excerpt_id, "text": "Une clé de cuivre."}])
    try:
        with pytest.raises(ValueError, match="source absente"):
            await assist(engine, question)
        assert requests[0]["messages"][1]["content"].find("Une clé de cuivre.") != -1
        output = requests[0]["response_format"]
        assert output["type"] == "json_schema" and output["json_schema"]["strict"] is True
        assert output["json_schema"]["schema"]["properties"]["sources"]["items"]["enum"] == [excerpt_id]
        assert "maxLength" not in output["json_schema"]["schema"]["properties"]["answer"]
        config.llm_base_url = "https://8.8.8.8/v1"
        with pytest.raises(ValueError, match="local"):
            await assist(engine, question)
        assert len(requests) == 1
    finally:
        await classifier.close()
