"""Public pairing and session-scoped host socket; no global service credentials."""
import asyncio
import contextlib
import json
from datetime import timedelta
from uuid import UUID

import httpx
from dungeonbot_contracts import WorkerEvent
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update

from . import models as m
from .domain import append_event, compute_access, ingest_worker, lock_session, session_access
from .gpu import effective_health
from .host_transport import HostPeer, session_health
from .privacy import was_erased
from .routes import DB, Actor, require_user
from .security import Principal, authenticate, aware, digest, now, secret

router = APIRouter()


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pairing_token: str = Field(min_length=40, max_length=100)


class AssistantQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=2000)
    model: Literal["fast", "smart"] = "fast"


class HostAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: str = Field(min_length=1, max_length=6000)
    sources: list[UUID] = Field(max_length=80)
    model: str | None = Field(default=None, max_length=200)


@router.post("/api/v1/sessions/{session_id}/assistant")
async def assistant(session_id: UUID, data: AssistantQuestion, request: Request, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, True)
    from .assistant_data import material, validated_sources
    from .builtin_plugins import registry_for

    if not registry_for(db).enabled("gm-assistant", session.settings_json):
        raise HTTPException(409, "Plugin Assistant du MD désactivé")
    from . import cloud_agents

    use_cloud = cloud_agents.enabled()
    if not use_cloud and session.settings_json.get("compute_mode") != "local_host":
        raise HTTPException(409, "Appairez un PC hôte pour utiliser l’assistant local")
    request.app.state.limiter.check(f"assistant:{actor.person.id}", 10, 60)
    rows = await material(db, session.id, 80)
    excerpts, remaining = [], 16000
    used = []
    for row in reversed(rows):
        text = row["text"][:min(2000, remaining)]
        if not text:
            continue
        excerpts.append({"id": row["id"], "text": text})
        used.append({"kind": "utterance", "id": row["id"], "revision": str(row["revision"])})
        remaining -= len(text)
        if not remaining:
            break
    before = session.event_seq
    await db.commit()
    try:
        if use_cloud:
            result = await cloud_agents.gm_assist(data.question, list(reversed(excerpts)), tier=data.model)
        else:
            result = await request.app.state.hosts.get(session.id).rpc("assistant", {
                "question": data.question, "excerpts": list(reversed(excerpts))})
        result = HostAnswer.model_validate(result).model_dump(mode="json")
        if not set(result["sources"]) <= {excerpt["id"] for excerpt in excerpts}:
            raise ValueError("Unprovided sources")
    except (httpx.HTTPError, ValueError, cloud_agents.LLMError):
        raise HTTPException(503, "Assistant indisponible") from None
    db.expire_all()
    actor = await authenticate(request, db)
    session, _, _ = await session_access(db, str(session_id), actor, True)
    await db.refresh(session)
    if not registry_for(db).enabled("gm-assistant", session.settings_json):
        raise HTTPException(409, "Plugin Assistant du MD désactivé")
    await validated_sources(db, session.campaign_id, used)
    if await db.scalar(select(m.SessionEvent.id).where(m.SessionEvent.session_id == str(session_id),
        m.SessionEvent.seq > before, m.SessionEvent.type == "privacy.erased").limit(1)):
        raise HTTPException(409, "La transcription a été effacée pendant la réponse ; recommencez")
    return {**result, "context_count": len(excerpts), "through_seq": before,
            "evidence": [excerpt for excerpt in reversed(excerpts) if excerpt["id"] in result["sources"]]}


async def lease_access(db, lease):
    if not lease or lease.revoked_at or aware(lease.expires_at) <= now():
        raise HTTPException(401, "Appairage expiré ou révoqué")
    auth = await db.get(m.AuthSession, lease.auth_session_id)
    if not auth or aware(auth.expires_at) <= now():
        raise HTTPException(401, "Autorisation de calcul expirée")
    person = await db.get(m.Person, auth.person_id)
    user = await db.get(m.User, auth.user_id) if auth.user_id else None
    if not person or not user or not user.is_active:
        raise HTTPException(401, "Compte hôte indisponible")
    return await compute_access(db, lease.session_id, Principal(auth, person, user))


@router.post("/api/v1/sessions/{session_id}/local-host", status_code=201)
async def pair(session_id: UUID, request: Request, db: DB, actor: Actor):
    require_user(actor)
    await compute_access(db, str(session_id), actor)
    session = await lock_session(db, str(session_id))
    await compute_access(db, str(session_id), actor)
    if session.status not in {"DRAFT", "READY", "PAUSED", "ENDED"}:
        raise HTTPException(409, "Mettez la partie en pause avant de changer son hôte")
    request.app.state.limiter.check(f"host-pair:{actor.person.id}", 10, 60)
    lease = await db.scalar(select(m.LocalHost).where(m.LocalHost.session_id == session.id))
    token = secret()
    if not lease:
        lease = m.LocalHost(session_id=session.id)
        db.add(lease)
    lease.auth_session_id = actor.auth.id
    lease.pairing_hash, lease.credential_hash = digest(token), None
    lease.pairing_expires_at = now() + timedelta(minutes=10)
    lease.expires_at = now() + timedelta(hours=12)
    lease.revoked_at = None
    session.settings_json = {**session.settings_json, "compute_mode": "local_host"}
    await append_event(db, session.id, "host.pairing", {"compute_mode": "local_host"}, f"host:{secret()}")
    await db.commit()
    await request.app.state.hosts.disconnect(session.id)
    return {"pairing_url": f"{request.app.state.config.public_origin}/host-pair#{token}",
            "expires_in": 600, "session_id": session.id}


@router.post("/api/v1/local-host/claim")
async def claim(data: Claim, request: Request, db: DB):
    request.app.state.limiter.check(f"host-claim:{request.client.host if request.client else 'unknown'}", 20, 60)
    lease = await db.scalar(select(m.LocalHost).where(m.LocalHost.pairing_hash == digest(data.pairing_token)))
    if lease is None:
        raise HTTPException(401, "Code déjà utilisé ou expiré")
    await lease_access(db, lease)
    credential = secret()
    result = await db.execute(update(m.LocalHost).where(
        m.LocalHost.id == lease.id, m.LocalHost.pairing_hash == digest(data.pairing_token),
        m.LocalHost.pairing_expires_at > now(), m.LocalHost.revoked_at.is_(None),
    ).values(pairing_hash=None, credential_hash=digest(credential)).returning(m.LocalHost.id)
        .execution_options(synchronize_session=False))
    if not result.scalar_one_or_none():
        raise HTTPException(401, "Code déjà utilisé ou expiré")
    await db.commit()
    return {"credential": credential, "session_id": lease.session_id,
            "expires_at": aware(lease.expires_at).isoformat()}


@router.delete("/api/v1/sessions/{session_id}/local-host", status_code=204)
async def revoke(session_id: UUID, request: Request, db: DB, actor: Actor):
    await compute_access(db, str(session_id), actor)
    await lock_session(db, str(session_id))
    _, _, manager = await compute_access(db, str(session_id), actor)
    lease = await db.scalar(select(m.LocalHost).where(m.LocalHost.session_id == str(session_id)))
    if lease and not manager:
        authorizer = await db.get(m.AuthSession, lease.auth_session_id)
        if not authorizer or authorizer.person_id != actor.person.id:
            raise HTTPException(403, "Seul le MJ ou le fournisseur de cette liaison peut la révoquer")
    if lease:
        lease.revoked_at, lease.pairing_hash, lease.credential_hash = now(), None, None
    await append_event(db, str(session_id), "host.revoked", {}, f"host-revoke:{secret()}")
    await db.commit()
    await request.app.state.hosts.disconnect(str(session_id))


@router.get("/api/v1/sessions/{session_id}/compute")
async def compute(session_id: UUID, request: Request, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor)
    return effective_health(request.app.state.config, await session_health(request.app, session))


async def host_event(app, peer, payload):
    data = WorkerEvent.model_validate(payload)
    if str(data.session_id) != peer.session_id:
        raise ValueError("Event outside paired lobby")
    async with app.state.db.sessions() as db:
        lease = await db.get(m.LocalHost, peer.lease_id)
        await lease_access(db, lease)
        if lease.credential_hash != peer.credential_hash:
            raise HTTPException(401, "Appairage remplacé")
        if await was_erased(db, data):
            return {"ack": data.idempotency_key, "disposition": "erased", "session_seq": None}
        session = await lock_session(db, peer.session_id)
        await db.refresh(lease)
        await lease_access(db, lease)
        if lease.credential_hash != peer.credential_hash:
            raise HTTPException(401, "Appairage remplacé")
        if await was_erased(db, data):
            await db.commit()
            return {"ack": data.idempotency_key, "disposition": "erased", "session_seq": None}
        event = await ingest_worker(db, data, session)
        await db.commit()
        return {"ack": data.idempotency_key, "session_seq": event.seq, "event_id": event.id}


@router.websocket("/ws/v1/local-host")
async def host_socket(ws: WebSocket):
    bearer = ws.headers.get("authorization", "")
    if not bearer.startswith("Bearer "):
        await ws.close(4401)
        return
    async with ws.app.state.db.sessions() as db:
        lease = await db.scalar(select(m.LocalHost).where(m.LocalHost.credential_hash == digest(bearer[7:])))
        try:
            await lease_access(db, lease)
        except HTTPException:
            await ws.close(4403)
            return
        lease_id, session_id = lease.id, lease.session_id
    broker = ws.app.state.hosts
    if session_id in broker.peers:
        await ws.close(4409)
        return
    await ws.accept()
    peer = HostPeer(ws, lease_id, session_id, digest(bearer[7:]))
    broker.peers[session_id] = peer
    events: asyncio.Queue[dict] = asyncio.Queue(maxsize=32)

    async def event_consumer():
        while True:
            message = await events.get()
            try:
                result = await host_event(ws.app, peer, message["payload"])
                await peer.send({"type": "event_ack", "id": message["id"], "ok": True, "data": result})
            except (ValueError, HTTPException):
                await peer.send({"type": "event_ack", "id": message.get("id"), "ok": False, "status": 403})
            finally:
                events.task_done()

    async def monitor():
        while True:
            await asyncio.sleep(5)
            async with ws.app.state.db.sessions() as db:
                current = await db.get(m.LocalHost, lease_id)
                await lease_access(db, current)
                if current.credential_hash != digest(bearer[7:]):
                    raise ValueError("Credential rotated")
            health = await peer.rpc("health", timeout=5)
            peer.health = effective_health(ws.app.state.config, health)

    async def reader():
        while True:
            raw = await ws.receive_text()
            # RPC results can carry a diagnostic trace (table status): larger bound than events.
            if len(raw) > 8_000_000:
                raise ValueError("Host message too large")
            message = json.loads(raw)
            if message["type"] != "result" and len(raw) > 2_000_000:
                raise ValueError("Host message too large")
            if message["type"] == "event":
                events.put_nowait(message)
            else:
                peer.receive(message)

    async def initialize():
        peer.health = effective_health(ws.app.state.config, await peer.rpc("health", timeout=5))
        await monitor()

    tasks = [asyncio.create_task(fn()) for fn in (reader, initialize, event_consumer)]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except (WebSocketDisconnect, RuntimeError, ValueError, KeyError, TypeError, HTTPException,
            httpx.HTTPError, asyncio.QueueFull):
        pass
    finally:
        for task in tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if broker.peers.get(session_id) is peer:
            broker.peers.pop(session_id, None)
        await peer.close()
