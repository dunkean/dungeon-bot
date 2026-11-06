"""A network stall must cost at most the audio it delayed, never the capture: transient trouble closes
with 1013 (the client retries), 4400 stays for real refusals (consent, access, malformed protocol)."""
import asyncio
import contextlib
import json
import socket
from datetime import timedelta
from time import monotonic, time

import httpx
import numpy as np
import pytest
import uvicorn
import websockets
from conftest import Browser, lobby, prepare
from dungeonbot import models as m
from dungeonbot import realtime, worker_link
from dungeonbot.host_transport import HostPeer, HostSendTimeout, HostStream
from dungeonbot_contracts.audio import AudioPacket, AudioTimeline, ClockSync
from dungeonbot_worker.table.ring import PhoneRing

FRAME = b"\0" * 640


async def until(predicate, timeout=3):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


class Worker:
    """Fake /internal/audio. `hold` freezes the reading side, like a worker busy loading a model."""

    def __init__(self):
        self.received = []
        self.hellos = []
        self.closes = 0
        self.hold = asyncio.Event()
        self.hold.set()

    @property
    def packets(self):
        return [item for item in self.received if isinstance(item, AudioPacket)]

    async def __call__(self, connection):
        async for raw in connection:
            await self.hold.wait()
            message = AudioPacket.decode(raw) if isinstance(raw, bytes) else json.loads(raw)
            self.received.append(message)
            if isinstance(message, dict) and message["type"] == "hello":
                self.hellos.append(message)
                await connection.send(json.dumps({"type": "hello_ack", "mode": "demo"}))
            elif isinstance(message, dict) and message["type"] == "close":
                self.closes += 1
                await connection.send(json.dumps({"type": "close_ack"}))
                return


@contextlib.asynccontextmanager
async def live_table(app, client, running_for=60):
    _, session_id = await lobby(client)
    device_id = await prepare(client, session_id)
    assert (await client.post(f"/api/v1/sessions/{session_id}/start")).status_code == 200
    async with app.state.db.sessions() as db:  # most tests need audio older than a brand new session
        session = await db.get(m.Session, session_id)
        session.started_at = session.started_at - timedelta(seconds=running_for)
        await db.commit()
    app.state.live_since[session_id] -= running_for * 1000
    worker = Worker()
    async with websockets.serve(worker, "127.0.0.1", 0, max_size=None) as gpu_server:
        app.state.config.gpu_url = f"http://127.0.0.1:{gpu_server.sockets[0].getsockname()[1]}"
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
        running = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            await until(lambda: server.started)

            def audio():
                return open_audio(client, session_id, device_id, port)

            audio.port = port
            yield session_id, device_id, worker, audio
        finally:
            server.should_exit = True
            await asyncio.wait_for(running, 15)


@contextlib.asynccontextmanager
async def open_audio(client, session_id, device_id, port):
    ticket = (await client.post(f"/api/v1/sessions/{session_id}/tickets",
                                json={"purpose": "audio", "device_id": device_id})).json()["ticket"]
    async with websockets.connect(f"ws://127.0.0.1:{port}/ws/v1/sessions/{session_id}/audio?ticket={ticket}",
                                  origin="http://test", max_size=None) as ws:
        yield ws


async def read_until(ws, kind):
    async with asyncio.timeout(5):
        while True:
            message = json.loads(await ws.recv())
            if message["type"] == kind:
                return message


async def synchronize(ws):
    hello = await read_until(ws, "hello")
    for index in range(3):
        await ws.send(json.dumps({"type": "sync", "id": str(index), "client_send": time() * 1000}))
        await read_until(ws, "sync")
        await ws.send(json.dumps({"type": "sync_result", "id": str(index), "client_recv": time() * 1000}))
        ack = await read_until(ws, "sync_ack")
    assert ack["reliable"]
    return hello


async def anchored(ws, *, age_ms=0.0, sample=0, at_ms=None):
    hello = await synchronize(ws)
    client_time = time() * 1000 - age_ms if at_ms is None else at_ms
    await ws.send(json.dumps({"type": "start", "client_time": client_time, "sample_index": sample}))
    await read_until(ws, "start_ack")
    return hello


async def closed_with(ws):
    with pytest.raises(websockets.ConnectionClosed):
        async with asyncio.timeout(5):
            while True:
                await ws.recv()
    return ws.close_code


async def gaps(client, session_id, reason):
    events = (await client.get(f"/api/v1/sessions/{session_id}/events?limit=1000")).json()
    return [event["payload"] for event in events
            if event["event_type"] == "audio.gap" and event["payload"].get("reason") == reason]


def test_clock_ignores_a_stalled_probe_and_keeps_its_estimate():
    clock = ClockSync()
    for _ in range(3):
        clock.observe(1000, 101000, 101000, 1020)
    before = (clock.offset_ms, len(clock.samples))
    # Top cause of last night's lost capture: this used to raise, which closed the socket with 4400.
    assert clock.observe(1000, 101000, 101000, 4500) == before[0]
    assert (clock.offset_ms, len(clock.samples)) == before and clock.reliable
    with pytest.raises(ValueError):
        clock.observe(float("nan"), 1, 1, 1)


async def test_hello_advertises_the_replay_limit_and_a_stalled_probe_keeps_the_socket(app, client):
    async with live_table(app, client) as (_, _, worker, audio), audio() as ws:
        hello = await anchored(ws)
        assert hello["max_start_age_ms"] == 20000
        await ws.send(json.dumps({"type": "sync", "id": "late", "client_send": time() * 1000 - 5000}))
        await read_until(ws, "sync")
        await ws.send(json.dumps({"type": "sync_result", "id": "late", "client_recv": time() * 1000}))
        assert (await read_until(ws, "sync_ack"))["reliable"]
        # An answer to a probe the server forgot is not a protocol error either.
        await ws.send(json.dumps({"type": "sync_result", "id": "forgotten", "client_recv": time() * 1000}))
        await read_until(ws, "sync_ack")
        await ws.send(AudioPacket(0, 0, FRAME).encode())
        await until(lambda: len(worker.packets) == 1)


async def test_late_align_is_ignored_and_the_stream_goes_on(app, client):
    async with live_table(app, client) as (_, _, worker, audio), audio() as ws:
        await anchored(ws)
        await ws.send(AudioPacket(0, 0, FRAME).encode())
        await ws.send(json.dumps({"type": "align", "client_time": time() * 1000 - 30000, "sample_index": 320}))
        assert (await read_until(ws, "alignment_ack"))["ignored"] is True
        await ws.send(json.dumps({"type": "align", "client_time": time() * 1000 + 30000, "sample_index": 320}))
        assert (await read_until(ws, "alignment_ack"))["ignored"] is True
        await ws.send(AudioPacket(1, 320, FRAME).encode())
        await until(lambda: len(worker.packets) == 2)
        assert not [m for m in worker.received if isinstance(m, dict) and m["type"] == "alignment"]


async def test_slow_worker_does_not_block_or_end_the_socket_on_align(app, client):
    async with live_table(app, client) as (_, _, worker, audio), audio() as ws:
        await anchored(ws)
        await ws.send(AudioPacket(0, 0, FRAME).encode())
        await until(lambda: len(worker.packets) == 1)
        worker.hold.clear()
        await ws.send(AudioPacket(1, 320, FRAME).encode())
        await ws.send(json.dumps({"type": "align", "client_time": time() * 1000, "sample_index": 640}))
        # Answered while the worker reads nothing: the receive loop no longer waits for the queue.
        async with asyncio.timeout(1):
            await read_until(ws, "alignment_ack")
        await ws.send(AudioPacket(2, 640, FRAME).encode())
        worker.hold.set()
        await until(lambda: len(worker.packets) == 3)
        order = [m.sequence if isinstance(m, AudioPacket) else m["type"] for m in worker.received]
        # The alignment still sits exactly between the audio it separates.
        assert order.index(1) < order.index("alignment") < order.index(2)


async def test_buffered_client_burst_is_kept_in_full(app, client):
    frames = 1000  # about 20 s of browser buffer: 3x the old token bucket, 20x the old queue
    async with live_table(app, client) as (session_id, _, worker, audio), audio() as ws:
        await anchored(ws, age_ms=frames * 20 + 500)
        for index in range(frames):
            await ws.send(AudioPacket(index, index * 320, FRAME).encode())
        await until(lambda: len(worker.packets) == frames, timeout=20)
        assert [p.sequence for p in worker.packets] == list(range(frames))
        assert await gaps(client, session_id, "backpressure") == []


async def test_overflow_is_one_gap_and_never_closes_the_stream(app, client, monkeypatch):
    monkeypatch.setattr(realtime, "MAX_QUEUED_FRAMES", 5)
    async with live_table(app, client) as (session_id, _, worker, audio), audio() as ws:
        await anchored(ws, age_ms=2000)
        await ws.send(AudioPacket(0, 0, FRAME).encode())
        await until(lambda: len(worker.packets) == 1)
        worker.hold.clear()
        for index in range(1, 60):
            await ws.send(AudioPacket(index, index * 320, FRAME).encode())
        await read_until(ws, "flow_control")
        worker.hold.set()
        await asyncio.sleep(0.3)
        await ws.send(AudioPacket(60, 60 * 320, FRAME).encode())
        await until(lambda: any(p.sequence == 60 for p in worker.packets))
        assert ws.close_code is None
        # Dozens of frames lost, a handful of ledger lines: one per episode, not one per frame.
        assert 1 <= len(await gaps(client, session_id, "backpressure")) <= 5


async def test_frames_over_the_budget_are_dropped_not_refused(app, client, monkeypatch):
    monkeypatch.setattr(realtime, "FRAME_BURST", 4)
    monkeypatch.setattr(realtime, "FRAME_REFILL_PER_SECOND", 0)
    async with live_table(app, client) as (session_id, _, worker, audio), audio() as ws:
        await anchored(ws, age_ms=2000)
        for index in range(20):
            await ws.send(AudioPacket(index, index * 320, FRAME).encode())
        await read_until(ws, "flow_control")
        await until(lambda: len(worker.packets) == 4)
        assert ws.close_code is None


async def test_late_first_packet_followed_by_catch_up_is_accepted(app, client):
    async with live_table(app, client) as (_, _, worker, audio), audio() as ws:
        await anchored(ws, age_ms=10000)
        # 8 s of sample positions within milliseconds: this used to be "audio faster than capture clock".
        await ws.send(AudioPacket(0, 0, FRAME).encode())
        await ws.send(AudioPacket(1, 8 * 16000, FRAME).encode())
        await until(lambda: len(worker.packets) == 2)
        assert ws.close_code is None


async def test_audio_from_the_future_retries_instead_of_stopping_the_capture(app, client):
    async with live_table(app, client) as (_, _, _, audio), audio() as ws:
        await anchored(ws)
        await ws.send(AudioPacket(0, 5 * 16000, FRAME).encode())
        assert await closed_with(ws) == 1013


@pytest.mark.parametrize("age_ms", [40000, -5000])
async def test_start_outside_the_replay_window_retries(app, client, age_ms):
    async with live_table(app, client) as (_, _, _, audio), audio() as ws:
        await synchronize(ws)
        await ws.send(json.dumps({"type": "start", "client_time": time() * 1000 - age_ms, "sample_index": 0}))
        assert await closed_with(ws) == 1013


async def test_malformed_protocol_is_still_a_final_refusal(app, client):
    async with live_table(app, client) as (_, _, _, audio), audio() as ws:
        await anchored(ws)
        await ws.send(b"not a packet at all, not even close to one")
        assert await closed_with(ws) == 4400
    async with live_table_again(app, client) as (_, _, _, audio), audio() as ws:
        await read_until(ws, "hello")
        await ws.send(json.dumps({"type": "start", "client_time": time() * 1000, "sample_index": 0}))
        assert await closed_with(ws) == 4400


@contextlib.asynccontextmanager
async def live_table_again(app, client):
    """Second stream in the same test: same app, another session of the same account."""
    campaign = (await client.get("/api/v1/campaigns")).json()[0]["id"]
    session_id = (await client.post(f"/api/v1/campaigns/{campaign}/sessions", json={"title": "Bis"})).json()["id"]
    device_id = await prepare(client, session_id)
    assert (await client.post(f"/api/v1/sessions/{session_id}/start")).status_code == 200
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
    running = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        await until(lambda: server.started)

        def audio():
            return open_audio(client, session_id, device_id, port)

        yield session_id, device_id, None, audio
    finally:
        server.should_exit = True
        await asyncio.wait_for(running, 15)


async def test_one_person_streams_from_two_devices_at_once(app, client):
    async with live_table(app, client) as (session_id, _, worker, audio):
        base = f"/api/v1/sessions/{session_id}"
        token = (await client.post(base + "/seat-link")).json()["url"].split("#", 1)[1]
        browsers = [Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") for _ in range(2)]
        pc, mobile = browsers

        async def mic(browser):
            own = (await browser.get(base)).json()["own_participant_id"]
            created = await browser.post(base + "/devices", json={"name": "Micro", "participant_ids": [own]})
            assert created.status_code == 201, created.text
            ready = await browser.patch(base + f"/devices/{created.json()['id']}", json={"status": "READY"})
            assert ready.status_code == 200, ready.text
            return created.json()["id"]

        async def muted(ws):
            await ws.send(json.dumps({"type": "mute"}))
            while (await read_until(ws, "ack")).get("control") != "mute":  # audio frames are acked too
                pass

        async def state():
            rows = (await client.get(base + "/roster")).json()["members"]
            return [row["mic"] for row in rows if row["player"] == "Robin"]

        try:
            claimed = await pc.post("/api/v1/seat-invite/claim", json={
                "token": token, "player": "Robin", "consents": ["capture", "voiceprint"]})
            person = claimed.json()["person"]["id"]
            again = await mobile.post("/api/v1/seat-invite/claim", json={"token": token, "player": "Robin"})
            assert again.json()["person"]["id"] == person
            devices = [await mic(pc), await mic(mobile)]
            assert devices[0] != devices[1]
            async with (open_audio(pc, session_id, devices[0], audio.port) as first,
                        open_audio(mobile, session_id, devices[1], audio.port) as second):
                await anchored(first)
                await anchored(second)
                await first.send(AudioPacket(0, 0, FRAME).encode())
                await second.send(AudioPacket(0, 0, FRAME).encode())
                await until(lambda: len(worker.packets) == 2)
                # Two streams, one owner: what the worker needs to attribute both to this person.
                assert {hello["stream_id"] for hello in worker.hellos} == set(devices)
                assert {hello["owner_person_id"] for hello in worker.hellos} == {person}
                assert await state() == ["on"]  # one member, not one per device

                # A second tab of the PC is refused on that device only.
                async with open_audio(pc, session_id, devices[0], audio.port) as tab:
                    assert await closed_with(tab) == 4409
                await first.send(AudioPacket(1, 320, FRAME).encode())
                await second.send(AudioPacket(1, 320, FRAME).encode())
                await until(lambda: len(worker.packets) == 4)

                await muted(first)
                assert await state() == ["on"]  # the other microphone still records
                await muted(second)
                assert await state() == ["muted"]
            await until(lambda: not app.state.audio_devices, timeout=5)
            assert await state() == ["off"]
        finally:
            for browser in browsers:
                await browser.aclose()


def age_holder(app, device_id, seconds):
    app.state.audio_holders[device_id].last_heard -= seconds


async def test_dead_holder_is_taken_over_at_once_on_the_same_worker_stream(app, client):
    async with live_table(app, client) as (session_id, device_id, worker, audio):
        async with audio() as dead:
            await anchored(dead, age_ms=2000)
            await dead.send(AudioPacket(0, 0, FRAME).encode())
            await until(lambda: len(worker.packets) == 1)
            # The phone lost the network: this socket stays open on the server, and nothing arrives.
            age_holder(app, device_id, realtime.HOLDER_SILENCE_SECONDS + 1)
            began = monotonic()
            async with audio() as fresh:
                await anchored(fresh, age_ms=1000, sample=50 * 320)
                await fresh.send(AudioPacket(0, 50 * 320, FRAME).encode())  # the client may restart its count
                await read_until(fresh, "connected")
                await until(lambda: len(worker.packets) == 2)
                measured = monotonic() - began
                assert await closed_with(dead) in {1000, 1006, 1012}
                assert len(worker.hellos) == 1 and not worker.closes
                kinds = [m.sequence if isinstance(m, AudioPacket) else m["type"] for m in worker.received]
                assert kinds == ["hello", 0, "alignment", 0]  # old audio, then the new anchor, then new audio
                align = worker.received[2]
                assert align["discontinuity"] is True and align["anchor_sample"] == 50 * 320
                # The old socket finished last, and did not undo the new one.
                await asyncio.sleep(0.2)
                async with app.state.db.sessions() as db:
                    assert (await db.get(m.CaptureDevice, device_id)).status == "CONNECTED"
                assert device_id in app.state.audio_devices
                await fresh.send(AudioPacket(1, 51 * 320, FRAME).encode())
                await until(lambda: len(worker.packets) == 3)
    print(f"reconnect after takeover, loopback: {measured * 1000:.0f} ms")
    assert measured < 1.5


async def test_live_holder_keeps_the_device_and_the_newcomer_gets_4409(app, client):
    async with live_table(app, client) as (_, device_id, worker, audio):
        async with audio() as live:
            await anchored(live, age_ms=2000)
            await live.send(AudioPacket(0, 0, FRAME).encode())
            await until(lambda: len(worker.packets) == 1)
            async with audio() as tab:
                assert await closed_with(tab) == 4409
            # Heard just now, after a quiet moment.
            age_holder(app, device_id, realtime.HOLDER_SILENCE_SECONDS + 1)
            await live.send(AudioPacket(1, 320, FRAME).encode())
            await until(lambda: len(worker.packets) == 2)
            async with audio() as tab:
                assert await closed_with(tab) == 4409
            await live.send(AudioPacket(2, 640, FRAME).encode())
            await until(lambda: len(worker.packets) == 3)
            assert live.close_code is None and len(worker.hellos) == 1


async def test_muted_holder_is_not_presumed_dead_after_three_seconds(app, client):
    async with live_table(app, client) as (_, device_id, worker, audio):
        async with audio() as quiet:
            await anchored(quiet, age_ms=2000)
            await quiet.send(AudioPacket(0, 0, FRAME).encode())
            await until(lambda: len(worker.packets) == 1)
            await quiet.send(json.dumps({"type": "mute"}))
            while (await read_until(quiet, "ack")).get("control") != "mute":
                pass
            age_holder(app, device_id, realtime.HOLDER_SILENCE_SECONDS + 1)
            async with audio() as tab:
                assert await closed_with(tab) == 4409
            # Really gone: the longer limit passed. The worker stream must not stay muted.
            age_holder(app, device_id, realtime.QUIET_HOLDER_SILENCE_SECONDS)
            async with audio() as fresh:
                await anchored(fresh, age_ms=1000, sample=50 * 320)
                await fresh.send(AudioPacket(9, 50 * 320, FRAME).encode())
                await until(lambda: len(worker.packets) == 2)
                kinds = [m["type"] for m in worker.received if isinstance(m, dict)]
                assert kinds == ["hello", "mute", "unmute", "alignment"]
                async with app.state.db.sessions() as db:
                    assert (await db.get(m.CaptureDevice, device_id)).status == "CONNECTED"


async def test_parked_stream_is_flushed_once_nobody_comes_back(app, client, monkeypatch):
    monkeypatch.setattr(worker_link, "LINK_GRACE_SECONDS", 0.2)
    async with live_table(app, client) as (_, device_id, worker, audio):
        async with audio() as ws:
            await anchored(ws, age_ms=2000)
            await ws.send(AudioPacket(0, 0, FRAME).encode())
            await until(lambda: len(worker.packets) == 1)
        await until(lambda: device_id not in app.state.audio_devices)
        await until(lambda: worker.closes == 1)
        assert not app.state.parked_links
        async with app.state.db.sessions() as db:
            assert (await db.get(m.CaptureDevice, device_id)).status == "DISCONNECTED"
        # The next socket simply opens a new stream.
        async with audio() as ws:
            await anchored(ws, age_ms=1000, sample=50 * 320)
            await ws.send(AudioPacket(1, 50 * 320, FRAME).encode())
            await until(lambda: len(worker.hellos) == 2 and len(worker.packets) == 2)


async def test_a_deliberate_end_flushes_at_once(app, client):
    async with live_table(app, client) as (session_id, device_id, worker, audio):
        async with audio() as ws:
            await anchored(ws, age_ms=2000)
            await ws.send(AudioPacket(0, 0, FRAME).encode())
            await until(lambda: len(worker.packets) == 1)
            await ws.send(json.dumps({"type": "close"}))
            await until(lambda: worker.closes == 1)
        assert not app.state.parked_links
        # The socket went without a word, then the player stopped the microphone.
        async with audio() as ws:
            await anchored(ws, age_ms=1000, sample=50 * 320)
            await ws.send(AudioPacket(1, 50 * 320, FRAME).encode())
            await until(lambda: len(worker.packets) == 2)
        await until(lambda: device_id in app.state.parked_links)
        stopped = await client.patch(f"/api/v1/sessions/{session_id}/devices/{device_id}", json={"status": "REGISTERED"})
        assert stopped.status_code == 200
        await until(lambda: worker.closes == 2)


async def test_refusals_reach_the_client_with_their_code(app, client):
    """A close before accept is a bare HTTP 403 for the client: it would retry without ever knowing why."""
    _, session_id = await lobby(client)
    device_id = await prepare(client, session_id)
    assert (await client.post(f"/api/v1/sessions/{session_id}/start")).status_code == 200
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
    running = asyncio.create_task(server.serve(sockets=[sock]))
    base = f"ws://127.0.0.1:{port}/ws/v1/sessions"

    async def code_of(path, origin="http://test"):
        async with websockets.connect(f"{base}/{path}", origin=origin) as ws:
            return await closed_with(ws)

    async def ticket(**body):
        return (await client.post(f"/api/v1/sessions/{session_id}/tickets", json=body)).json()["ticket"]

    async def device_status(status):
        async with app.state.db.sessions() as db:
            (await db.get(m.CaptureDevice, device_id)).status = status
            await db.commit()

    try:
        await until(lambda: server.started)
        assert await code_of(f"{session_id}/events?ticket=wrong") == 4401
        assert await code_of(f"{session_id}/audio?ticket=wrong") == 4401
        assert await code_of(f"{session_id}/events?ticket=wrong", origin="http://evil") == 4403
        assert await code_of("not-a-uuid/events?ticket=wrong") == 4400
        assert await code_of(f"{session_id}/events?ticket={await ticket(purpose='events')}&after_seq=-1") == 4400
        # Ticket granted, then the previous socket of this device ended: a retry solves it, not a refusal.
        granted = await ticket(purpose="audio", device_id=device_id)
        await device_status("DISCONNECTED")
        assert await code_of(f"{session_id}/audio?ticket={granted}") == 1013
        # A device suspended for its consents stays a real refusal.
        await device_status("READY")
        granted = await ticket(purpose="audio", device_id=device_id)
        await device_status("SUSPENDED")
        assert await code_of(f"{session_id}/audio?ticket={granted}") == 4403
    finally:
        server.should_exit = True
        await asyncio.wait_for(running, 15)


async def test_replay_lands_at_its_true_time_and_skips_what_was_delivered(app, client):
    async with live_table(app, client) as (session_id, _, worker, audio):
        captured_at = time() * 1000 - 12000
        async with audio() as ws:
            await anchored(ws, at_ms=captured_at)
            for index in range(10):
                await ws.send(AudioPacket(index, index * 320, FRAME).encode())
            await until(lambda: len(worker.packets) == 10)
        await until(lambda: not app.state.audio_devices, timeout=5)
        started_ms = worker.hellos[0]["anchor_ms"]
        # New socket, replay from the ring: 5 frames were delivered, 5 are new, the anchor is 12 s old.
        async with audio() as ws:
            await anchored(ws, at_ms=captured_at + 5 * 20, sample=5 * 320)
            for index in range(5, 15):
                await ws.send(AudioPacket(100 + index, index * 320, FRAME).encode())
            await until(lambda: len(worker.packets) == 15)
        await asyncio.sleep(0.1)
        assert [p.sample_index // 320 for p in worker.packets] == list(range(15))
        # One worker stream throughout: the new socket took it over instead of flushing it.
        assert len(worker.hellos) == 1
        second = next(item for item in worker.received if isinstance(item, dict) and item.get("discontinuity"))
        assert second["anchor_sample"] == 10 * 320
        # Where the frame was captured, not where it happened to arrive.
        assert second["anchor_ms"] == pytest.approx(started_ms + 200, abs=50)
        assert await gaps(client, session_id, "socket_down") == []


async def test_reconnection_records_one_measured_socket_down_gap(app, client):
    async with live_table(app, client) as (session_id, _, worker, audio):
        async with audio() as ws:
            await anchored(ws, age_ms=3000)
            await ws.send(AudioPacket(0, 0, FRAME).encode())
            await until(lambda: len(worker.packets) == 1)
        await until(lambda: not app.state.audio_devices, timeout=5)
        async with audio() as ws:
            await anchored(ws, age_ms=1000, sample=100 * 320)
            await ws.send(AudioPacket(1, 100 * 320, FRAME).encode())
            await ws.send(AudioPacket(2, 101 * 320, FRAME).encode())
            await until(lambda: len(worker.packets) == 3)
        found = await gaps(client, session_id, "socket_down")
        assert len(found) == 1
        assert found[0]["end_ms"] - found[0]["start_ms"] == pytest.approx(2000, abs=500)


async def test_replay_never_publishes_audio_captured_during_a_pause(app, client):
    async with live_table(app, client) as (session_id, _, worker, audio):
        assert (await client.post(f"/api/v1/sessions/{session_id}/pause")).status_code == 200
        await asyncio.sleep(0.1)
        assert (await client.post(f"/api/v1/sessions/{session_id}/resume")).status_code == 200
        async with audio() as ws:
            await anchored(ws, age_ms=5000)
            await ws.send(AudioPacket(0, 0, FRAME).encode())  # 5 s old: before the resume
            await ws.send(AudioPacket(1, 5 * 16000, FRAME).encode())  # just captured
            await until(lambda: len(worker.packets) == 1)
        assert worker.packets[0].sequence == 1
        assert worker.hellos[0]["anchor_ms"] >= 0


async def sync_status(ws, ident):
    await ws.send(json.dumps({"type": "sync", "id": ident, "client_send": time() * 1000}))
    await read_until(ws, "sync")
    await ws.send(json.dumps({"type": "sync_result", "id": ident, "client_recv": time() * 1000}))
    return (await read_until(ws, "sync_ack"))["session_status"]


async def test_a_phone_is_told_once_to_stop_and_can_see_the_resume_without_sending(app, client):
    async with live_table(app, client) as (session_id, _, worker, audio), audio() as ws:
        await anchored(ws)
        await ws.send(AudioPacket(0, 0, FRAME).encode())
        await until(lambda: len(worker.packets) == 1)
        assert await sync_status(ws, "live") == "LIVE"

        assert (await client.post(f"/api/v1/sessions/{session_id}/pause")).status_code == 200
        await ws.send(AudioPacket(1, 320, FRAME).encode())
        assert (await read_until(ws, "capture_state"))["state"] == "PAUSED"
        await ws.send(AudioPacket(2, 640, FRAME).encode())
        assert await sync_status(ws, "paused") == "PAUSED"  # no second capture_state came before this
        assert len(worker.packets) == 1

        assert (await client.post(f"/api/v1/sessions/{session_id}/resume")).status_code == 200
        assert await sync_status(ws, "resumed") == "LIVE"


async def test_every_sync_ack_carries_the_status_after_a_restart_of_the_api(app, client):
    async with live_table(app, client) as (session_id, _, _, audio), audio() as ws:
        await synchronize(ws)
        app.state.session_states.pop(session_id, None)
        assert await sync_status(ws, "restarted") == "LIVE"


async def test_a_second_pause_is_announced_again(app, client):
    async with live_table(app, client) as (session_id, _, worker, audio), audio() as ws:
        await anchored(ws)
        await ws.send(AudioPacket(0, 0, FRAME).encode())
        await until(lambda: len(worker.packets) == 1)
        for round_index in range(2):
            assert (await client.post(f"/api/v1/sessions/{session_id}/pause")).status_code == 200
            index = 1 + 2 * round_index
            await ws.send(AudioPacket(index, index * 320, FRAME).encode())
            assert (await read_until(ws, "capture_state"))["state"] == "PAUSED"
            assert (await client.post(f"/api/v1/sessions/{session_id}/resume")).status_code == 200
            # Dropped by the capture floor, being anchored before the resume, but it ends the announcement.
            await ws.send(AudioPacket(index + 1, (index + 1) * 320, FRAME).encode())
            assert await sync_status(ws, f"round {round_index}") == "LIVE"


async def test_audio_older_than_the_session_never_reaches_the_worker(app, client):
    async with live_table(app, client, running_for=0) as (_, _, worker, audio), audio() as ws:
        await anchored(ws, age_ms=25000)
        await ws.send(AudioPacket(0, 0, FRAME).encode())
        await ws.send(AudioPacket(1, 25 * 16000, FRAME).encode())
        await until(lambda: len(worker.packets) == 1)
        assert worker.packets[0].sequence == 1
        # The worker refuses a negative anchor, and a clamped one would shift all the later audio.
        assert 0 <= worker.hellos[0]["anchor_ms"] < 2000


def test_older_anchor_keeps_the_timeline_exact():
    timeline = AudioTimeline(32000, 500.0)
    assert timeline.at(32000 + 16000) == 1500.0
    # Live alignment 20 s later agrees with the replayed anchor: no discontinuity, no slew.
    update = timeline.update(32000 + 20 * 16000, 20500.0)
    assert update["discontinuity"] is False and update["clock_delta_ms"] == 0
    assert AudioTimeline(0, -5000.0).at(5 * 16000) == 0


def test_table_ring_places_replay_at_its_true_slot_and_drops_final_slots():
    ring = PhoneRing(60)
    frame = np.ones(320, dtype=np.int16)
    ring.write(0, 0.0, frame, 0.0)
    ring.write(320, 20.0, frame, 0.0)
    ring.mark_gap()  # the stream of the dead socket closed
    # A replay reaching back before the last final slot: that part is dropped, the rest fits its slot.
    ring.write(160, 10.0, np.ones(640, dtype=np.int16), 1.0)
    assert ring.cursor == 800 and ring.dropped_samples == 480
    reached = ring.reached
    # Much later, at its true position: a gap on the session timeline, not a shift of the audio.
    ring.mark_gap()
    ring.write(16000, 1000.0, frame, 2.0)
    assert ring.cursor == 1000 * 16 + 320
    assert ring.reached >= reached


async def test_slow_host_link_costs_a_frame_not_the_stream():
    class SlowSocket:
        def __init__(self):
            self.sent = []
            self.stalled = True

        async def send_bytes(self, data):
            if self.stalled:
                await asyncio.sleep(1)
            self.sent.append(data)

        async def send_json(self, data):
            await self.send_bytes(json.dumps(data).encode())

    peer = HostPeer(SlowSocket(), "lease", "session")
    with pytest.raises(HostSendTimeout):
        await peer.send(b"frame", timeout=0.01)
    # Still an "unavailable" error for the RPC callers, and the peer stays usable.
    assert isinstance(HostSendTimeout("x"), httpx.ConnectError) and not peer.closed
    peer.ws.stalled = False
    stream = HostStream(peer, "00000000-0000-0000-0000-000000000001")
    await stream.send(b"frame")
    assert len(peer.ws.sent) == 1 and not stream.closed


async def test_cut_upload_is_a_clean_answer_not_a_server_error(app):
    sent = []
    messages = [{"type": "http.request", "body": b"partial", "more_body": True}, {"type": "http.disconnect"}]

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": "/api/v1/voice-profiles/enroll/x/takes", "raw_path": b"/", "query_string": b"",
             "headers": [(b"origin", b"http://test"), (b"host", b"test")], "client": ("127.0.0.1", 1),
             "server": ("test", 80), "root_path": ""}
    await app(scope, receive, send)
    start = next(message for message in sent if message["type"] == "http.response.start")
    assert start["status"] == 400


async def test_a_cut_stream_stops_at_the_api_and_comes_back(app, client):
    """The phone keeps sending and is told nothing: only the server side changes."""
    async with live_table(app, client) as (session_id, device_id, worker, audio), audio() as ws:
        await anchored(ws)
        url = f"/api/v1/sessions/{session_id}/devices/{device_id}/cut"
        await ws.send(AudioPacket(0, 0, FRAME).encode())
        await until(lambda: len(worker.packets) == 1)
        assert (await client.post(url, json={"cut": True})).status_code == 200
        await asyncio.sleep(0.6)  # the socket reads the cut list twice a second
        await ws.send(AudioPacket(1, 320, FRAME).encode())
        await until(lambda: any(item == {"type": "mute"} for item in worker.received))
        for index in range(2, 6):
            await ws.send(AudioPacket(index, index * 320, FRAME).encode())
        await asyncio.sleep(0.1)
        assert len(worker.packets) == 1
        assert (await client.post(url, json={"cut": False})).status_code == 200
        await asyncio.sleep(0.6)
        await ws.send(AudioPacket(6, 6 * 320, FRAME).encode())
        await until(lambda: len(worker.packets) == 2)
        assert worker.packets[-1].sequence == 6
        assert any(item == {"type": "unmute"} for item in worker.received)
        assert not await gaps(client, session_id, "socket_down")


async def test_the_gm_streams_from_a_phone_and_a_pc_at_once_and_the_pc_has_no_owner(app, client):
    """Same account on two devices: two streams, and the PC, which hears the room, is nobody's microphone."""
    _, session_id = await lobby(client)
    base = f"/api/v1/sessions/{session_id}"
    token = (await client.post(base + "/seat-link")).json()["url"].split("#", 1)[1]
    assert (await client.post("/api/v1/seat-invite/claim", json={"token": token, "player": "Robin"})).status_code == 200
    phone_id = await prepare(client, session_id)
    own = (await client.get(base)).json()["own_participant_id"]
    pc_id = (await client.post(base + "/devices", json={"name": "Micro de Robin", "participant_ids": [own]})).json()["id"]
    assert (await client.patch(f"{base}/devices/{pc_id}", json={"status": "READY"})).status_code == 200
    assert (await client.post(base + "/start")).status_code == 200
    async with app.state.db.sessions() as db:
        session = await db.get(m.Session, session_id)
        session.started_at = session.started_at - timedelta(seconds=60)
        await db.commit()
    app.state.live_since[session_id] -= 60_000
    worker = Worker()
    async with websockets.serve(worker, "127.0.0.1", 0, max_size=None) as gpu_server:
        app.state.config.gpu_url = f"http://127.0.0.1:{gpu_server.sockets[0].getsockname()[1]}"
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
        running = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            await until(lambda: server.started)

            async def stream(device_id, agent):
                ticket = (await client.post(base + "/tickets", json={"purpose": "audio", "device_id": device_id})).json()["ticket"]
                return await websockets.connect(
                    f"ws://127.0.0.1:{sock.getsockname()[1]}/ws/v1/sessions/{session_id}/audio?ticket={ticket}",
                    origin="http://test", max_size=None, user_agent_header=agent)

            on_phone = await stream(phone_id, "Mozilla/5.0 (Linux; Android 14) Chrome/142.0 Mobile Safari/537.36")
            on_pc = await stream(pc_id, "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/142.0 Safari/537.36")
            for ws in (on_phone, on_pc):
                await anchored(ws)
                await ws.send(AudioPacket(0, 0, FRAME).encode())
            await until(lambda: len(worker.hellos) == 2 and len(worker.packets) == 2)
            owners = {hello["stream_id"]: hello["owner_person_id"] for hello in worker.hellos}
            assert owners[phone_id] and owners[pc_id] is None
            row = next(row for row in (await client.get(base + "/roster")).json()["members"] if row["player"] == "Robin")
            assert row["mic"] == "on" and sorted(stream["client"] for stream in row["streams"]) == ["pc", "phone"]
            await on_phone.close()
            await on_pc.close()
        finally:
            server.should_exit = True
            await asyncio.wait_for(running, 15)
