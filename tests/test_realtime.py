import asyncio
import json
import socket
from time import time

import uvicorn
import websockets
from conftest import lobby, prepare
from dungeonbot_contracts.audio import AudioPacket


async def until(predicate, timeout=3):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_vm_forwards_reanchors_and_records_suspension_gaps(app, client):
    _, session_id = await lobby(client)
    device_id = await prepare(client, session_id)
    await client.post(f"/api/v1/sessions/{session_id}/start")
    private_messages = []

    async def gpu(connection):
        assert connection.request.headers["Authorization"] == "Bearer " + app.state.config.service_secret
        async for raw in connection:
            message = AudioPacket.decode(raw) if isinstance(raw, bytes) else json.loads(raw)
            private_messages.append(message)
            if isinstance(message, dict) and message["type"] == "hello":
                await connection.send(json.dumps({"type": "hello_ack", "mode": "demo"}))
            elif isinstance(message, dict) and message["type"] == "close":
                await connection.send(json.dumps({"type": "close_ack"}))
                return

    async with websockets.serve(gpu, "127.0.0.1", 0) as gpu_server:
        gpu_port = gpu_server.sockets[0].getsockname()[1]
        app.state.config.gpu_url = f"http://127.0.0.1:{gpu_port}"
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
        running = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            await until(lambda: server.started)
            ticket = (
                await client.post(
                    f"/api/v1/sessions/{session_id}/tickets",
                    json={"purpose": "audio", "device_id": device_id},
                )
            ).json()["ticket"]
            async with websockets.connect(
                f"ws://127.0.0.1:{port}/ws/v1/sessions/{session_id}/audio?ticket={ticket}",
                origin="http://test",
            ) as ws:
                assert json.loads(await ws.recv())["type"] == "hello"
                for i in range(3):
                    await ws.send(json.dumps({"type": "sync", "id": str(i), "client_send": time() * 1000}))
                    assert json.loads(await ws.recv())["type"] == "sync"
                    await ws.send(
                        json.dumps({"type": "sync_result", "id": str(i), "client_recv": time() * 1000})
                    )
                    ack = json.loads(await ws.recv())
                assert ack["reliable"]
                await ws.send(json.dumps({"type": "start", "client_time": time() * 1000, "sample_index": 0}))
                assert json.loads(await ws.recv())["type"] == "start_ack"
                await ws.send(AudioPacket(0, 0, b"\0" * 640).encode())
                await until(lambda: any(isinstance(m, AudioPacket) for m in private_messages))
                # A REST mute must also gate the live binary transport.
                await client.patch(
                    f"/api/v1/sessions/{session_id}/devices/{device_id}", json={"status": "MUTED"}
                )
                await asyncio.sleep(0.55)
                await ws.send(AudioPacket(1, 320, b"\0" * 640).encode())
                await asyncio.sleep(0.1)
                assert len([m for m in private_messages if isinstance(m, AudioPacket)]) == 1
                await ws.send(json.dumps({"type": "mute"}))
                await asyncio.sleep(0.4)
                await ws.send(json.dumps({"type": "unmute"}))
                await ws.send(
                        json.dumps({"type": "align", "client_time": time() * 1000, "sample_index": 640})
                )
                await ws.send(AudioPacket(2, 640, b"\0" * 640).encode())
                await until(lambda: len([m for m in private_messages if isinstance(m, AudioPacket)]) == 2)
                alignment = next(
                    m for m in private_messages if isinstance(m, dict) and m["type"] == "alignment"
                )
                assert alignment["discontinuity"]
                assert alignment["clock_delta_ms"] > 250
                assert alignment["sample_period_ms"] == 1 / 16
                assert private_messages.index(alignment) < next(
                    i
                    for i, m in enumerate(private_messages)
                    if isinstance(m, AudioPacket) and m.sequence == 2
                )
                events = (await client.get(f"/api/v1/sessions/{session_id}/events")).json()
                assert any(
                    e["event_type"] == "audio.gap" and e["payload"]["reason"] == "capture_clock_jump"
                    for e in events
                )
        finally:
            server.should_exit = True
            await asyncio.wait_for(running, 5)
