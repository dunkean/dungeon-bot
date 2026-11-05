"""Bounded multiplexing over an authenticated, outgoing PC connection.

One API process, matching the existing WS ticket/rate limiter deployment.
Binary frames carry a 16-byte channel UUID followed by the original PCM packet.
"""
import asyncio
import contextlib
import json
from time import monotonic
from uuid import UUID, uuid4

import httpx
import websockets

STREAM_CONTROL_TIMEOUT_SECONDS = 8


def unavailable():
    return httpx.ConnectError("Hôte local indisponible")


class HostSendTimeout(httpx.ConnectError):
    """The host link was too slow for one message; the connection itself is not known to be dead.

    Still an "unavailable" error for RPC callers. The audio relay treats it as one dropped frame.
    """


class HostStream:
    def __init__(self, peer, channel):
        self.peer, self.channel = peer, channel
        self.messages: asyncio.Queue[str | None] = asyncio.Queue(maxsize=8)
        self.closed = False

    async def send(self, data):
        if self.closed:
            raise websockets.WebSocketException("Flux hôte fermé")
        if isinstance(data, bytes):
            await self.peer.send(UUID(self.channel).bytes + data)
        else:
            # Control frames are rare and matter more than one audio frame: give them longer.
            await self.peer.send({"type": "stream", "channel": self.channel, "data": data},
                                 timeout=STREAM_CONTROL_TIMEOUT_SECONDS)

    async def recv(self):
        item = await self.messages.get()
        if item is None:
            raise websockets.WebSocketException("Connexion hôte perdue")
        return item

    def abort(self):
        self.closed = True
        while not self.messages.empty():
            self.messages.get_nowait()
        self.messages.put_nowait(None)

    async def close(self):
        if not self.closed:
            with contextlib.suppress(Exception):
                await self.peer.send({"type": "stream_close", "channel": self.channel})
        self.abort()
        self.peer.streams.pop(self.channel, None)


class HostPeer:
    def __init__(self, ws, lease_id, session_id, credential_hash=None):
        self.ws, self.lease_id, self.session_id = ws, lease_id, session_id
        self.credential_hash = credential_hash
        self.pending = {}
        self.streams = {}
        self.health = {"ready": False, "detail": "Validation de la pile locale"}
        self.last_seen = monotonic()
        self.lock = asyncio.Lock()
        self.closed = False

    async def send(self, message, timeout=2):
        if self.closed:
            raise unavailable()
        async with self.lock:
            try:
                async with asyncio.timeout(timeout):
                    if isinstance(message, bytes):
                        await self.ws.send_bytes(message)
                    else:
                        await self.ws.send_json(message)
            except TimeoutError as error:
                raise HostSendTimeout("Hôte local trop lent") from error
            except (RuntimeError, OSError) as error:
                raise unavailable() from error

    async def rpc(self, operation, payload=None, timeout=40):
        if len(self.pending) >= 32:
            raise unavailable()
        ident = str(uuid4())
        future = asyncio.get_running_loop().create_future()
        self.pending[ident] = future
        try:
            # PCM payloads (voice question, enrolment: up to ~1.3 MB base64) need more than 2 s to drain.
            large = isinstance(payload, dict) and "pcm" in payload
            await self.send({"type": "rpc", "id": ident, "operation": operation, "payload": payload},
                            timeout=15 if large else 2)
            async with asyncio.timeout(timeout):
                result = await future
            if not result.get("ok"):
                raise httpx.HTTPStatusError("Échec du calcul local", request=httpx.Request("POST", "http://local-host"),
                                           response=httpx.Response(result.get("status", 503)))
            return result["data"]
        except TimeoutError as error:
            raise unavailable() from error
        finally:
            self.pending.pop(ident, None)

    async def open_stream(self, hello):
        if len(self.streams) >= 32:
            raise unavailable()
        channel = str(uuid4())
        stream = HostStream(self, channel)
        self.streams[channel] = stream
        try:
            await self.rpc("open", {"channel": channel, "hello": hello}, timeout=8)
            # The regular relay checks this ACK before forwarding any PCM.
            stream.messages.put_nowait(json.dumps({"type": "hello_ack", **self.health}))
            return stream
        except Exception:
            await stream.close()
            raise

    def receive(self, message):
        self.last_seen = monotonic()
        if message["type"] == "result":
            future = self.pending.get(message.get("id"))
            if future and not future.done():
                future.set_result(message)
        elif message["type"] == "stream":
            stream = self.streams.get(message.get("channel"))
            if stream:
                try:
                    stream.messages.put_nowait(message["data"])
                except asyncio.QueueFull:
                    stream.abort()
        elif message["type"] == "stream_closed":
            stream = self.streams.get(message.get("channel"))
            if stream:
                stream.abort()
        else:
            raise ValueError("Unsupported host message")

    async def close(self):
        self.closed = True
        for future in self.pending.values():
            if not future.done():
                future.set_exception(unavailable())
        for stream in list(self.streams.values()):
            stream.abort()
        with contextlib.suppress(Exception):
            await self.ws.close(1013)


class HostBroker:
    def __init__(self):
        self.peers = {}

    def get(self, session_id):
        peer = self.peers.get(session_id)
        if not peer or peer.closed or monotonic() - peer.last_seen > 15:
            raise unavailable()
        return peer

    async def disconnect(self, session_id):
        peer = self.peers.pop(session_id, None)
        if peer:
            await peer.close()

    async def close(self):
        for session_id in list(self.peers):
            await self.disconnect(session_id)


async def session_health(app, session):
    if session.settings_json.get("compute_mode") != "local_host":
        if not app.state.config.server_worker_enabled:
            return {"ready": False, "mode": "unavailable", "detail": "Appairez un PC hôte pour ce lobby"}
        return await app.state.gpu.health()
    try:
        peer = app.state.hosts.get(session.id)
        return {**peer.health, "compute_mode": "local_host", "connected": True}
    except httpx.HTTPError:
        return {"ready": False, "mode": "unavailable", "compute_mode": "local_host",
                "connected": False, "detail": "Démarrez et appairez DungeonBot Hôte sur le PC du fournisseur de calcul"}


async def session_control(app, session, data):
    if session.settings_json.get("compute_mode") == "local_host":
        return await app.state.hosts.get(session.id).rpc("control", data)
    return await app.state.gpu.control(data)


async def privacy_control(app, data):
    # Every connected local worker receives revocations, even if its lobby is paused.
    # On disconnect the agent purges its session's transient audio/identity caches.
    for peer in list(app.state.hosts.peers.values()):
        payload = data
        if data.get("action") == "refresh_person" and peer.session_id not in data.get("session_ids", []):
            payload = {"action": "revoke_person", "person_id": data["person_id"]}
        await peer.rpc("control", payload)
    if app.state.config.server_worker_enabled:
        return await app.state.gpu.control(data)
    return {"erased": True, "refreshed": True, "revoked": True}


async def personal_compute(app, db, actor, session_id=None):
    """Resolve an explicitly selected lobby; never send a voice to an unrelated PC."""
    if session_id is None:
        if not app.state.config.server_worker_enabled:
            from fastapi import HTTPException

            raise HTTPException(409, "Ouvrez Ma voix depuis votre lobby pour choisir le PC hôte")
        return None
    from .domain import session_access

    session, _, _ = await session_access(db, str(session_id), actor)
    if session.settings_json.get("compute_mode") == "local_host":
        return app.state.hosts.get(session.id)
    return None
