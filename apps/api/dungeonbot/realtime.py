import asyncio
import contextlib
import json
import logging
from datetime import timedelta
from time import monotonic, time
from uuid import UUID

import httpx
import websockets
from dungeonbot_contracts.audio import AudioPacket, AudioTimeline, ClockSync, PacketTracker
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from sqlalchemy import select, update

from . import models as m
from .domain import (
    append_event,
    event_json,
    game_context,
    game_notes,
    lock_session,
    seat_mode,
    seat_people,
    session_access,
    session_tuning,
)
from .gpu import worker_compatible
from .host_transport import session_health
from .routes import check_device_consents, cipher
from .security import Principal, aware, digest, now, secret

router = APIRouter()


async def ws_auth(ws, session_id, purpose):
    if ws.headers.get("origin") != ws.app.state.config.public_origin:
        await ws.close(4403)
        return None
    async with ws.app.state.db.sessions() as db:
        token_hash = digest(ws.query_params.get("ticket", ""))
        # Atomic consumption; two racing sockets cannot use the same ticket.
        result = await db.execute(
            update(m.WSTicket)
            .where(
                m.WSTicket.token_hash == token_hash,
                m.WSTicket.session_id == session_id,
                m.WSTicket.purpose == purpose,
                m.WSTicket.used_at.is_(None),
                m.WSTicket.expires_at > now(),
            )
            .values(used_at=now())
            .returning(m.WSTicket.id)
        )
        ticket_id = result.scalar_one_or_none()
        if not ticket_id:
            await ws.close(4401)
            return None
        ticket = await db.get(m.WSTicket, ticket_id)
        auth = await db.get(m.AuthSession, ticket.auth_session_id)
        if not auth or aware(auth.expires_at) <= now():
            await ws.close(4401)
            return None
        user = await db.get(m.User, auth.user_id) if auth.user_id else None
        person = await db.get(m.Person, auth.person_id)
        actor = Principal(auth, person, user)
        if (user and not user.is_active) or not person:
            await ws.close(4401)
            return None
        try:
            await session_access(db, session_id, actor)
            if purpose == "audio":
                device = await db.get(m.CaptureDevice, ticket.device_id)
                participant = (
                    await db.get(m.SessionParticipant, device.owner_participant_id) if device else None
                )
                if not participant or participant.person_id != person.id or participant.left_at:
                    raise HTTPException(403, "Appareil interdit")
                if device.status not in {"READY", "CONNECTED", "MUTED"}:
                    raise HTTPException(409, "Microphone non préparé")
                await check_device_consents(db, device)
        except HTTPException:
            await ws.close(4403)
            return None
        await db.commit()
        return actor, ticket.device_id


async def revalidate(ws, db, session_id, auth_id):
    auth = await db.get(m.AuthSession, auth_id)
    if not auth or aware(auth.expires_at) <= now():
        raise HTTPException(401, "Session de connexion expirée")
    person = await db.get(m.Person, auth.person_id)
    user = await db.get(m.User, auth.user_id) if auth.user_id else None
    if not person or (user and not user.is_active):
        raise HTTPException(401, "Compte indisponible")
    return await session_access(db, session_id, Principal(auth, person, user))


@router.websocket("/ws/v1/sessions/{session_id}/events")
async def event_socket(ws: WebSocket, session_id: str):
    try:
        session_id = str(UUID(session_id))
    except ValueError:
        await ws.close(4400)
        return
    authenticated = await ws_auth(ws, session_id, "events")
    if not authenticated:
        return
    actor, _ = authenticated
    try:
        cursor = int(ws.query_params.get("after_seq", "0"))
        if cursor < 0:
            raise ValueError
    except ValueError:
        await ws.close(4400)
        return
    await ws.accept()
    try:
        while True:
            async with ws.app.state.db.sessions() as db:
                session, _, _ = await revalidate(ws, db, session_id, actor.auth.id)
                if cursor > session.event_seq:
                    await ws.send_json({"type": "resync_required", "last_seq": session.event_seq})
                    cursor = 0
                rows = (
                    await db.scalars(
                        select(m.SessionEvent)
                        .where(m.SessionEvent.session_id == session_id, m.SessionEvent.seq > cursor)
                        .order_by(m.SessionEvent.seq)
                        .limit(250)
                    )
                ).all()
                for row in rows:
                    await ws.send_json(event_json(row))
                    cursor = row.seq
            if not rows:
                await ws.send_json({"type": "heartbeat", "last_seq": cursor})
                try:
                    message = await asyncio.wait_for(ws.receive_text(), timeout=0.5)
                    if message == "close":
                        break
                except TimeoutError:
                    pass
    except (WebSocketDisconnect, RuntimeError):
        pass
    except HTTPException:
        await ws.close(4403)


async def audio_gap(ws, session_id, device_id, reason, start_ms=None, end_ms=None):
    payload = {
        "device_id": device_id,
        "reason": reason,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "needs_review": True,
    }
    async with ws.app.state.db.sessions() as db:
        await append_event(db, session_id, "audio.gap", payload, f"gap:{secret()}")
        await db.commit()
    await ws.send_json({"type": "gap", **payload})


async def session_roster(db, session_id):
    """Names only (no identifiers beyond person ids) so the text model can label speakers.

    Prepared table (seats): exactly the seated players, with the names/characters/GM role the
    lobby owner typed (the owner's screen is not a speaker)."""
    session = await db.get(m.Session, session_id)
    seats = seat_people(session.settings_json if session else {})
    if seats or seat_mode(session.settings_json if session else {}):
        return [{"person_id": person_id, "name": str(seat.get("player") or "?")[:60],
                 "character": str(seat["character"])[:60] if seat.get("character") else None,
                 "role": "gm" if seat.get("role") == "gm" else "player"}
                for person_id, seat in seats.items()][:60]
    rows = (await db.execute(
        select(m.SessionParticipant, m.Person, m.Character)
        .join(m.Person, m.Person.id == m.SessionParticipant.person_id)
        .outerjoin(m.Character, m.Character.id == m.SessionParticipant.character_id)
        .where(m.SessionParticipant.session_id == session_id, m.SessionParticipant.left_at.is_(None))
    )).all()
    return [{"person_id": participant.person_id, "name": person.display_name[:60],
             "character": character.name[:60] if character else None,
             "role": "gm" if participant.role in {"owner", "co_gm", "moderator"} else "player"}
            for participant, person, character in rows][:60]


async def worker_hello(ws, session_id, device_id, actor):
    async with ws.app.state.db.sessions() as db:
        session = await db.get(m.Session, session_id)
        campaign = await db.get(m.Campaign, session.campaign_id)
        profiles = (
            await db.scalars(
                select(m.VoiceProfile)
                .join(m.SessionParticipant, m.SessionParticipant.person_id == m.VoiceProfile.person_id)
                .where(
                    m.SessionParticipant.session_id == session_id,
                    m.SessionParticipant.left_at.is_(None),
                    m.VoiceProfile.revoked_at.is_(None),
                    (m.VoiceProfile.expires_at.is_(None) | (m.VoiceProfile.expires_at > now())),
                    select(m.Consent.id).where(m.Consent.person_id == m.VoiceProfile.person_id,
                                              m.Consent.scope == "capture", m.Consent.withdrawn_at.is_(None)).exists(),
                )
            )
        ).all()
        candidates = []
        seated = seat_people(session.settings_json)
        for profile in profiles:
            if (seated or seat_mode(session.settings_json)) and profile.person_id not in seated:
                continue  # prepared table: only seated players can be recognised
            consent = await db.get(m.Consent, profile.consent_id)
            if consent and not consent.withdrawn_at:
                candidates.append(
                    {
                        "person_id": profile.person_id,
                        "model_id": profile.model_id,
                        "embeddings": json.loads(cipher(ws).decrypt(profile.embedding_ciphertext)),
                    }
                )
        # Physical identity may be matched to any consented session candidate. Phone ownership is
        # only a reviewable fallback hint when no voiceprint matches (table phones hear everyone).
        device = await db.get(m.CaptureDevice, device_id)
        owner = await db.get(m.SessionParticipant, device.owner_participant_id) if device else None
        return {
            "owner_person_id": owner.person_id if owner and owner.left_at is None else None,
            "type": "hello",
            "schema_version": 1,
            "session_id": session_id,
            "stream_id": device_id,
            "generation": secret(),
            "candidates": candidates,
            "remote_llm_opt_in": session.settings_json.get("remote_llm_opt_in", False),
            "dictionary": campaign.settings_json.get("dictionary", []),
            **({"game_context": notes} if (notes := game_notes(
                game_context(session.settings_json, campaign.settings_json))) else {}),
            "roster": await session_roster(db, session_id),
            "mode": ws.app.state.config.app_mode,
            # Full validated tuning (defaults merged): the worker decides the pipeline from it and
            # every reconnect (1012 after a non-live change) picks up the current values.
            "tuning": session_tuning(session.settings_json).model_dump(),
        }


@router.websocket("/ws/v1/sessions/{session_id}/audio")
async def audio_socket(ws: WebSocket, session_id: str):
    try:
        session_id = str(UUID(session_id))
    except ValueError:
        await ws.close(4400)
        return
    authenticated = await ws_auth(ws, session_id, "audio")
    if not authenticated:
        return
    actor, device_id = authenticated
    if device_id in ws.app.state.audio_devices:
        await ws.close(4409)
        return
    ws.app.state.audio_devices.add(device_id)
    await ws.accept()
    config = ws.app.state.config
    tracker, clock = PacketTracker(), ClockSync()
    pending_sync: dict[str, tuple[float, float, float]] = {}
    anchor_ms, anchor_sample = None, None
    timeline = None
    started_epoch_ms = None
    connected = False
    gpu_ws = None
    sender_task = None
    queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=50)  # ≤ 2 seconds of PCM, no disk spool.
    last_check = 0.0
    first_received, first_sample = None, None
    muted = False
    device_muted = False
    capture_state = "READY"
    retained = bytearray()
    retained_start_sample = None
    retained_start_ms = None
    retain_audio = False
    frames_window, window_started = 300.0, monotonic()

    async def save_retained_audio():
        nonlocal retained_start_sample, retained_start_ms
        if not retained:
            return
        assert retained_start_sample is not None and retained_start_ms is not None
        async with ws.app.state.db.sessions() as db:
            try:
                session = await lock_session(db, session_id)
            except HTTPException:
                retained.clear()
                return
            device = await db.get(m.CaptureDevice, device_id)
            if not session or not device or not session.settings_json.get("retain_audio"):
                retained.clear()
                return
            try:
                await check_device_consents(db, device)
            except HTTPException:
                retained.clear()
                return
            db.add(
                m.RetainedAudio(
                    session_id=session_id,
                    device_id=device_id,
                    start_sample=retained_start_sample,
                    end_sample=retained_start_sample + len(retained) // 2,
                    start_ms=retained_start_ms,
                    end_ms=retained_start_ms + len(retained) / 32,
                    audio_ciphertext=cipher(ws).encrypt(bytes(retained)),
                    retention_until=now()
                    + timedelta(days=session.settings_json.get("audio_retention_days", 1)),
                )
            )
            await db.commit()
        retained.clear()
        retained_start_sample, retained_start_ms = None, None

    async def sender():
        while True:
            item = await queue.get()
            try:
                assert gpu_ws is not None
                await asyncio.wait_for(gpu_ws.send(item), 2)
            finally:
                queue.task_done()

    async def disconnect_gpu():
        nonlocal gpu_ws, sender_task, connected
        if sender_task:
            sender_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await sender_task
        if gpu_ws:
            with contextlib.suppress(Exception):
                await gpu_ws.close()
        gpu_ws, sender_task, connected = None, None, False
        while not queue.empty():
            queue.get_nowait()
            queue.task_done()

    async def gpu_send_json(message):
        """Control frame to the worker. A stream the worker closed (code 1012 after a tuning change,
        restart...) is dropped here and reopened with a fresh hello on the next audio packet instead of
        failing the phone's socket."""
        if not gpu_ws:
            return
        try:
            await gpu_ws.send(json.dumps(message))
        except (websockets.WebSocketException, OSError):
            await disconnect_gpu()

    try:
        await ws.send_json(
            {
                "type": "hello",
                "protocol_version": 1,
                "sample_rate": 16000,
                "device_id": device_id,
                "sync_required": 3,
            }
        )
        while True:
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                break
            if "text" in message:
                if len(message["text"]) > 4096:
                    raise ValueError("control message too large")
                control = json.loads(message["text"])
                kind = control.get("type")
                if kind == "sync":
                    ident = str(control.get("id", ""))[:80]
                    stamp = time() * 1000
                    if len(pending_sync) >= 12:
                        pending_sync.clear()
                    pending_sync[ident] = (control["client_send"], stamp, time() * 1000)
                    await ws.send_json(
                        {
                            "type": "sync",
                            "id": ident,
                            "client_send": control["client_send"],
                            "server_recv": pending_sync[ident][1],
                            "server_send": pending_sync[ident][2],
                        }
                    )
                elif kind == "sync_result":
                    sent, received, replied = pending_sync.pop(str(control["id"]))
                    clock.observe(sent, received, replied, control["client_recv"])
                    await ws.send_json(
                        {
                            "type": "sync_ack",
                            "reliable": clock.reliable,
                            "uncertainty_ms": clock.uncertainty_ms,
                        }
                    )
                elif kind in {"start", "align"}:
                    if not clock.reliable:
                        raise ValueError("clock not synchronized")
                    async with ws.app.state.db.sessions() as db:
                        session, _, _ = await revalidate(ws, db, session_id, actor.auth.id)
                        if not session.started_at:
                            raise ValueError("session not started")
                        started_epoch_ms = aware(session.started_at).timestamp() * 1000
                    mapped = clock.server_time(float(control["client_time"]))
                    if abs(mapped - time() * 1000) > 2000:
                        raise ValueError("capture anchor too old")
                    sample_index = control["sample_index"]
                    if not isinstance(sample_index, int) or not 0 <= sample_index <= 2**53:
                        raise ValueError("invalid capture anchor")
                    if tracker.expected_sample is not None and sample_index < tracker.expected_sample:
                        raise ValueError("anchor precedes received audio")
                    session_ms = max(0, mapped - started_epoch_ms)
                    if timeline is None:
                        timeline = AudioTimeline(sample_index, session_ms)
                    else:
                        await save_retained_audio()
                        update = timeline.update(sample_index, session_ms)
                        # A dead sender (worker closed the stream, e.g. 1012) is replaced on the next
                        # packet with a fresh hello carrying the new anchor: skip the alignment frame.
                        if connected and gpu_ws and sender_task and not sender_task.done():
                            await asyncio.wait_for(queue.join(), 2)
                            await gpu_send_json(
                                {
                                    "type": "alignment",
                                    **update,
                                    "alignment_uncertainty_ms": clock.uncertainty_ms,
                                }
                            )
                        if update["discontinuity"]:
                            tracker = PacketTracker()
                            await audio_gap(
                                ws,
                                session_id,
                                device_id,
                                "capture_clock_jump",
                                min(session_ms, session_ms - update["clock_delta_ms"]),
                                max(session_ms, session_ms - update["clock_delta_ms"]),
                            )
                    anchor_ms, anchor_sample = timeline.anchor_ms, timeline.anchor_sample
                    await ws.send_json(
                        {
                            "type": "start_ack" if kind == "start" else "alignment_ack",
                            "anchor_ms": anchor_ms,
                            "drift_ppm": (timeline.sample_period_ms * 16 - 1) * 1e6,
                        }
                    )
                elif kind in {"mute", "unmute", "pause", "resume", "device_change"}:
                    muted = kind in {"mute", "pause", "device_change"}
                    tracker = PacketTracker()
                    async with ws.app.state.db.sessions() as db:
                        device = await db.get(m.CaptureDevice, device_id)
                        if not device:
                            raise HTTPException(410, "Microphone effacé")
                        await check_device_consents(db, device)
                        if device.status not in {"READY", "CONNECTED", "MUTED"}:
                            raise HTTPException(409, "Microphone non préparé")
                        device.status = "MUTED" if muted else "CONNECTED"
                        device_muted = muted
                        await append_event(
                            db,
                            session_id,
                            "device.muted" if muted else "device.unmuted",
                            {"device_id": device_id},
                            f"mute:{secret()}",
                        )
                        await db.commit()
                    if gpu_ws:
                        await gpu_send_json({"type": kind})
                    last_check = 0
                    await ws.send_json({"type": "ack", "control": kind})
                elif kind == "close":
                    break
                else:
                    raise ValueError("unsupported control")
                continue
            raw = message.get("bytes")
            if raw is None:
                continue
            packet = AudioPacket.decode(raw)
            missing = tracker.observe(packet)
            if anchor_ms is None or anchor_sample is None or packet.sample_index < anchor_sample:
                raise ValueError("audio before clock anchor")
            # Token bucket: 50 frames/s nominal; mobile networks deliver queued frames in bursts
            # (the client buffers up to ~100 frames), so allow a burst before refusing the stream.
            # "audio faster than capture clock" below still bounds the sustained rate.
            tick = monotonic()
            frames_window = min(300.0, frames_window + (tick - window_started) * 60)
            window_started = tick
            if frames_window < 1:
                raise ValueError("audio frame rate exceeded")
            frames_window -= 1
            if first_received is None:
                first_received, first_sample = monotonic(), packet.sample_index
            elapsed_audio = (packet.sample_index - first_sample) / 16000
            if elapsed_audio > monotonic() - first_received + 2:
                raise ValueError("audio faster than capture clock")
            assert timeline is not None
            frame_ms = timeline.at(packet.sample_index)
            if missing:
                await audio_gap(
                    ws, session_id, device_id, "dropped_packets", frame_ms - missing / 16, frame_ms
                )
            if monotonic() - last_check >= 0.5:
                async with ws.app.state.db.sessions() as db:
                    session, _, _ = await revalidate(ws, db, session_id, actor.auth.id)
                    device = await db.get(m.CaptureDevice, device_id)
                    if not device:
                        raise HTTPException(410, "Microphone effacé")
                    await check_device_consents(db, device)
                    capture_state = session.status
                    retain_audio = session.settings_json.get("retain_audio", False)
                    if device.status not in {"READY", "CONNECTED", "MUTED"}:
                        raise HTTPException(409, "Appareil suspendu ou non préparé")
                    device_muted = device.status == "MUTED"
                    if session.status in {"ENDED", "STOPPING"}:
                        break
                last_check = monotonic()
            capture_state = ws.app.state.session_states.get(session_id, capture_state)
            if capture_state != "LIVE" or muted or device_muted:
                continue
            # The worker may close the lobby streams on purpose (code 1012 after a non-live tuning change):
            # detect it before queueing audio into a dead socket, then reopen with a fresh hello below.
            if gpu_ws and (
                (sender_task and sender_task.done())
                or getattr(gpu_ws, "closed", False) is True
                or getattr(gpu_ws, "close_code", None) is not None
            ):
                await disconnect_gpu()
                await audio_gap(
                    ws,
                    session_id,
                    device_id,
                    "gpu_transport_lost",
                    frame_ms,
                    frame_ms + packet.sample_count / 16,
                )
            if not connected:
                try:
                    async with ws.app.state.db.sessions() as db:
                        session = await db.get(m.Session, session_id)
                        local_host = session.settings_json.get("compute_mode") == "local_host"
                        if not (await session_health(ws.app, session)).get("ready"):
                            raise OSError("Compute unavailable")
                    url = (
                        config.gpu_url.replace("https://", "wss://").replace("http://", "ws://")
                        + "/internal/audio"
                    )
                    hello = await worker_hello(ws, session_id, device_id, actor)
                    hello.update(
                        {
                            "anchor_ms": frame_ms,
                            "anchor_sample": packet.sample_index,
                            "alignment_uncertainty_ms": clock.uncertainty_ms,
                            "sample_period_ms": timeline.sample_period_ms,
                        }
                    )
                    if local_host:
                        gpu_ws = await ws.app.state.hosts.get(session_id).open_stream(hello)
                    else:
                        gpu_ws = await websockets.connect(
                            url,
                            additional_headers={"Authorization": "Bearer " + config.service_secret},
                            ssl=ws.app.state.gpu.ssl_context if url.startswith("wss://") else None,
                            open_timeout=2, proxy=None, max_size=1024 * 1024, max_queue=8,
                        )
                        await gpu_ws.send(json.dumps(hello))
                    ack = json.loads(await asyncio.wait_for(gpu_ws.recv(), 5))
                    if ack.get("type") != "hello_ack":
                        raise ValueError("worker rejected stream")
                    if not worker_compatible(config, ack.get("mode")):
                        raise ValueError("production worker required")
                    connected = True
                    sender_task = asyncio.create_task(sender())
                    async with ws.app.state.db.sessions() as db:
                        device = await db.get(m.CaptureDevice, device_id)
                        device.status = "CONNECTED"
                        await append_event(
                            db,
                            session_id,
                            "device.connected",
                            {"device_id": device_id},
                            f"connected:{secret()}",
                        )
                        await db.commit()
                    await ws.send_json(
                        {"type": "connected", "mode": ack.get("mode"), "worker": ack.get("models")}
                    )
                except (OSError, TimeoutError, websockets.WebSocketException, ValueError, httpx.HTTPError):
                    await disconnect_gpu()
                    await audio_gap(
                        ws,
                        session_id,
                        device_id,
                        "gpu_unavailable",
                        frame_ms,
                        frame_ms + packet.sample_count / 16,
                    )
                    # Close promptly; browser retries with backoff. Do not silently discard future audio.
                    await ws.close(1013)
                    break
            if queue.full():
                await audio_gap(
                    ws, session_id, device_id, "backpressure", frame_ms, frame_ms + packet.sample_count / 16
                )
                await ws.send_json({"type": "flow_control", "action": "drop", "buffer_ms": 2000})
            else:
                queue.put_nowait(raw)
                if retain_audio:
                    if (
                        retained
                        and retained_start_sample is not None
                        and packet.sample_index != retained_start_sample + len(retained) // 2
                    ):
                        await save_retained_audio()
                    if not retained:
                        retained_start_sample, retained_start_ms = packet.sample_index, frame_ms
                    retained.extend(packet.pcm)
                    if len(retained) >= 32000:
                        await save_retained_audio()
            if packet.sequence % 25 == 0:
                await ws.send_json({"type": "ack", "sequence": packet.sequence, "queue_depth": queue.qsize()})
    except (WebSocketDisconnect, RuntimeError):
        pass
    except (ValueError, KeyError, TypeError, HTTPException, websockets.WebSocketException, httpx.HTTPError) as error:
        # Only fixed protocol diagnostics: never log audio, auth tickets or ASR text.
        safe_reasons = {"invalid sync RTT", "capture anchor too old", "anchor precedes received audio",
                        "audio frame rate exceeded", "audio faster than capture clock", "audio before clock anchor",
                        "duplicate or reordered sequence", "reordered samples", "clock not synchronized"}
        reason = str(error) if isinstance(error, ValueError) and str(error) in safe_reasons else type(error).__name__
        logging.getLogger(__name__).warning("Audio transport rejected: %s", reason)
        with contextlib.suppress(Exception):
            await ws.send_json(
                {"type": "error", "detail": "Flux invalide, consentement retiré ou accès révoqué"}
            )
            await ws.close(4400)
    finally:
        with contextlib.suppress(Exception):
            await save_retained_audio()
        if connected and gpu_ws:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(queue.join(), 3)
                await gpu_ws.send(json.dumps({"type": "close"}))
                await asyncio.wait_for(gpu_ws.recv(), config.worker_flush_timeout_seconds)
        await disconnect_gpu()
        ws.app.state.audio_devices.discard(device_id)
        async with ws.app.state.db.sessions() as db:
            device = await db.get(m.CaptureDevice, device_id)
            if device:
                if device.status not in {"SUSPENDED", "REGISTERED"}:
                    device.status = "DISCONNECTED"
                await append_event(
                    db,
                    session_id,
                    "device.disconnected",
                    {"device_id": device_id},
                    f"disconnected:{secret()}",
                )
                await db.commit()
        with contextlib.suppress(Exception):
            await ws.close()
