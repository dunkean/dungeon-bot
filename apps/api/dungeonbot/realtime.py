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
    announce_roster,
    append_event,
    cut_streams,
    event_json,
    game_context,
    game_notes,
    lock_session,
    roster_changed,
    seat_mode,
    seat_people,
    session_access,
    session_tuning,
)
from .gpu import worker_compatible
from .host_transport import session_health
from .roster import client_kind
from .routes import check_device_consents, cipher
from .security import Principal, aware, digest, now, secret
from .worker_link import AudioHolder, WorkerLink, adopt, park

router = APIRouter()

# A native client replays its ring after a reconnect. It is told a shorter limit than the one enforced,
# so that the time spent connecting never turns an honest replay into a refusal.
MAX_START_AGE_MS = 30_000
ADVERTISED_START_AGE_MS = 20_000
# Clock tolerance: an `align` further off is ignored, a frame or `start` further ahead is refused.
MAX_CLOCK_SKEW_MS = 2_000
# 30 s of 20 ms frames, about 1 MB of PCM per microphone: the 20 s a client may buffer, plus a margin.
# Bounded, RAM only. Control frames share the queue to keep their order against the audio.
MAX_QUEUED_FRAMES = 1_500
RESERVED_CONTROL_FRAMES = 100
# Token bucket: 50 frames/s nominal. The burst absorbs a released client buffer; frames over budget are
# dropped as a gap. The capture-time rule is what bounds a client sending faster than real time.
FRAME_BURST = 1_500
FRAME_REFILL_PER_SECOND = 60
BACKPRESSURE_REPORT_MS = 5_000
SOCKET_DOWN_MIN_MS = 500
# Without a frame or control message for this long, the socket holding a device is presumed dead and a
# new authenticated socket for that device takes over. A muted or paused client sends no frames, only a
# clock probe about every 10 s, so it gets a longer limit: a live holder must keep its device.
HOLDER_SILENCE_SECONDS = 3
QUIET_HOLDER_SILENCE_SECONDS = 15


class RetryStream(Exception):
    """Transient condition: the client must reconnect (close 1013), never stop capturing (4400)."""


async def refuse(ws, code):
    """Accept, then close: a close before accept reaches the client as a bare HTTP 403, without the code."""
    await ws.accept()
    await ws.close(code)


async def ws_auth(ws, session_id, purpose):
    if ws.headers.get("origin") != ws.app.state.config.public_origin:
        await refuse(ws, 4403)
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
            await refuse(ws, 4401)
            return None
        ticket = await db.get(m.WSTicket, ticket_id)
        auth = await db.get(m.AuthSession, ticket.auth_session_id)
        if not auth or aware(auth.expires_at) <= now():
            await refuse(ws, 4401)
            return None
        user = await db.get(m.User, auth.user_id) if auth.user_id else None
        person = await db.get(m.Person, auth.person_id)
        actor = Principal(auth, person, user)
        if (user and not user.is_active) or not person:
            await refuse(ws, 4401)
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
                if device.status == "DISCONNECTED":
                    # The previous socket of this device ended after this ticket was granted. A client
                    # stops on 4403; the next ticket makes the device ready again.
                    await db.commit()
                    await refuse(ws, 1013)
                    return None
                if device.status not in {"READY", "CONNECTED", "MUTED"}:
                    raise HTTPException(409, "Microphone non préparé")
                await check_device_consents(db, device)
        except HTTPException:
            await refuse(ws, 4403)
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
        await refuse(ws, 4400)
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
        await refuse(ws, 4400)
        return
    await ws.accept()
    # Per person: another tab of someone already online changes nothing for the others.
    client = client_kind(ws.headers.get("user-agent"))
    if ws.app.state.presence.join(session_id, actor.person.id, client):
        await announce_roster(ws.app, session_id)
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
    finally:
        if ws.app.state.presence.leave(session_id, actor.person.id, client):
            await announce_roster(ws.app, session_id)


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
        phone_owner = owner.person_id if owner and owner.left_at is None else None
        table_mic = client_kind(ws.headers.get("user-agent")) == "pc"  # hears the room, not its owner
        if seat_mode(session.settings_json) and (table_mic or phone_owner not in seated):
            phone_owner = None  # at a table only seated people speak, whoever runs this phone
        return {
            "owner_person_id": phone_owner,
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
        await refuse(ws, 4400)
        return
    authenticated = await ws_auth(ws, session_id, "audio")
    if not authenticated:
        return
    actor, device_id = authenticated
    state = ws.app.state
    # No await until the device is ours: two sockets cannot both win it.
    holder = state.audio_holders.get(device_id)
    took_over = holder is not None
    if holder is not None:
        quiet = holder.muted or state.session_states.get(session_id) != "LIVE"
        if monotonic() - holder.last_heard < (QUIET_HOLDER_SILENCE_SECONDS if quiet else HOLDER_SILENCE_SECONDS):
            # A live connection keeps the microphone; only this newcomer is told so.
            await refuse(ws, 4409)
            return
        holder.superseded = True
        inherited, holder.link = holder.link, None
        holder.task.cancel()  # possibly stuck on a dead network until the server pings it out
    else:
        inherited = adopt(state, device_id)
    me = AudioHolder.now(inherited)
    state.audio_holders[device_id] = me
    state.audio_devices.add(device_id)
    state.audio_clients[device_id] = client_kind(ws.headers.get("user-agent"))
    adopted = inherited is not None
    await ws.accept()
    if took_over:
        async with state.db.sessions() as db:
            device = await db.get(m.CaptureDevice, device_id)
            if device and device.status == "MUTED":
                device.status = "READY"  # that socket's mute: this one tells its own
                await db.commit()
    await announce_roster(ws.app, session_id)
    config = ws.app.state.config
    forwarded = state.audio_progress.setdefault(session_id, {})  # device -> end of forwarded audio
    # Where the previous socket of this device stopped, to measure the hole once audio flows again.
    previous_end = forwarded.get(device_id)
    tracker, clock = PacketTracker(), ClockSync()
    pending_sync: dict[str, tuple[float, float, float]] = {}
    anchor_ms, anchor_sample = None, None
    timeline = None
    started_epoch_ms = None
    capture_floor = 0.0  # epoch ms: audio captured earlier was paused or precedes the session
    keep_link = True  # false once the end is deliberate or a refusal: nobody should adopt the stream
    last_check = 0.0
    muted = False
    device_muted = False
    stream_cut = False  # the organiser cut this stream: the phone does not know, its frames stop here
    capture_state = "READY"
    told_state = None  # status last announced to a phone still sending while the session is not live
    retained = bytearray()
    retained_start_sample = None
    retained_start_ms = None
    retain_audio = False
    frames_window, window_started = float(FRAME_BURST), monotonic()
    drop_start_ms: float | None = None
    drop_end_ms = 0.0

    async def session_status():
        """Current status, even for a phone sending nothing: it learns the end of a pause from this.
        A restarted API has no entry until the next transition, and must not report a live session as
        anything else."""
        status = state.session_states.get(session_id)
        if status is None:
            async with state.db.sessions() as db:
                session = await db.get(m.Session, session_id)
                status = session.status if session else "ENDED"
        return status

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

    async def disconnect_gpu():
        link, me.link = me.link, None
        if link:
            await link.drop()

    def gpu_send_json(message):
        """Control frame to the worker. A dead stream (code 1012 after a tuning change, restart...) is
        reopened with a fresh hello on the next audio packet."""
        if me.link:
            me.link.control(message)

    async def mark_connected(link):
        async with ws.app.state.db.sessions() as db:
            device = await db.get(m.CaptureDevice, device_id)
            device.status = "CONNECTED"
            await append_event(db, session_id, "device.connected", {"device_id": device_id}, f"connected:{secret()}")
            await db.commit()
        await ws.send_json({"type": "connected", "mode": link.mode, "worker": link.models})

    async def report_drops():
        nonlocal drop_start_ms
        if drop_start_ms is not None:
            start, drop_start_ms = drop_start_ms, None
            await audio_gap(ws, session_id, device_id, "backpressure", start, drop_end_ms)

    try:
        await ws.send_json(
            {
                "type": "hello",
                "protocol_version": 1,
                "sample_rate": 16000,
                "device_id": device_id,
                "sync_required": 3,
                "max_start_age_ms": ADVERTISED_START_AGE_MS,
            }
        )
        while True:
            message = await ws.receive()
            me.last_heard = monotonic()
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
                    # An answer to a forgotten probe (long stall) carries no information.
                    probe = pending_sync.pop(str(control["id"]), None)
                    if probe is not None:
                        clock.observe(*probe, control["client_recv"])
                    await ws.send_json(
                        {
                            "type": "sync_ack",
                            "reliable": clock.reliable,
                            "uncertainty_ms": clock.uncertainty_ms,
                            "session_status": await session_status(),
                        }
                    )
                elif kind in {"start", "align"}:
                    if not clock.samples:
                        raise ValueError("clock not synchronized")
                    sample_index = control["sample_index"]
                    if not isinstance(sample_index, int) or not 0 <= sample_index <= 2**53:
                        raise ValueError("invalid capture anchor")
                    client_time = float(control["client_time"])
                    async with ws.app.state.db.sessions() as db:
                        session, _, _ = await revalidate(ws, db, session_id, actor.auth.id)
                        if not session.started_at:
                            raise ValueError("session not started")
                        started_epoch_ms = aware(session.started_at).timestamp() * 1000
                        if timeline is None:
                            resumed = await db.scalar(
                                select(m.SessionEvent.occurred_at)
                                .where(m.SessionEvent.session_id == session_id,
                                       m.SessionEvent.type.in_(["session.resumed", "session.reopened"]))
                                .order_by(m.SessionEvent.seq.desc())
                                .limit(1)
                            )
                            capture_floor = aware(resumed).timestamp() * 1000 if resumed else started_epoch_ms
                    age_ms = time() * 1000 - clock.server_time(client_time) if clock.reliable else None
                    if timeline is None:
                        # Without an anchor nothing can be placed on the timeline: start over, not stop.
                        if age_ms is None or not -MAX_CLOCK_SKEW_MS <= age_ms <= MAX_START_AGE_MS:
                            raise RetryStream("capture anchor out of range")
                        # Kept even if negative: frames before the session are dropped below, and a
                        # clamped anchor would shift all the later audio.
                        timeline = AudioTimeline(sample_index, clock.server_time(client_time) - started_epoch_ms)
                    elif age_ms is None or abs(age_ms) > MAX_CLOCK_SKEW_MS:
                        # Delivered late by a stalled socket, or the clock is uncertain for now: the
                        # current anchor stays valid and the client sends another one in about 10 s.
                        await ws.send_json({"type": "alignment_ack", "anchor_ms": anchor_ms, "ignored": True,
                                            "drift_ppm": (timeline.sample_period_ms * 16 - 1) * 1e6})
                        continue
                    else:
                        if tracker.expected_sample is not None and sample_index < tracker.expected_sample:
                            raise ValueError("anchor precedes received audio")
                        await save_retained_audio()
                        session_ms = max(0, clock.server_time(client_time) - started_epoch_ms)
                        update = timeline.update(sample_index, session_ms)
                        gpu_send_json({"type": "alignment", **update,
                                       "alignment_uncertainty_ms": clock.uncertainty_ms})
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
                        device_muted = me.muted = muted
                        await append_event(
                            db,
                            session_id,
                            "device.muted" if muted else "device.unmuted",
                            {"device_id": device_id},
                            f"mute:{secret()}",
                        )
                        await roster_changed(db, session_id)
                        await db.commit()
                    if not stream_cut:
                        gpu_send_json({"type": kind})
                        if me.link:
                            me.link.muted = muted
                    last_check = 0
                    await ws.send_json({"type": "ack", "control": kind})
                elif kind == "close":
                    keep_link = False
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
            tick = monotonic()
            frames_window = min(float(FRAME_BURST), frames_window + (tick - window_started) * FRAME_REFILL_PER_SECOND)
            window_started = tick
            over_budget = frames_window < 1
            if not over_budget:
                frames_window -= 1
            assert timeline is not None and started_epoch_ms is not None
            frame_ms = timeline.at(packet.sample_index)
            # Audio cannot be captured in the future. Lateness is fine (stall, catch-up, replay), so a
            # late first packet is no reason to refuse what follows, yet the sustained rate stays bounded.
            if started_epoch_ms + frame_ms > time() * 1000 + MAX_CLOCK_SKEW_MS:
                raise RetryStream("capture time ahead of clock")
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
                    me.muted = muted or device_muted
                    if session.status in {"ENDED", "STOPPING"}:
                        keep_link = False
                        break
                    now_cut = device_id in cut_streams(session.settings_json)
                last_check = monotonic()
                if now_cut != stream_cut:
                    stream_cut = now_cut
                    # A chosen silence, as for a mute: the worker closes the column, and no hole is reported.
                    previous_end = None
                    forwarded.pop(device_id, None)
                    if not (muted or device_muted):
                        gpu_send_json({"type": "mute" if stream_cut else "unmute"})
                        if me.link:
                            me.link.muted = stream_cut
            capture_state = ws.app.state.session_states.get(session_id, capture_state)
            if capture_state == "LIVE":
                told_state = None
            elif capture_state != told_state:
                # Audio is not wanted now. The phone stops sending, and sync_ack tells it when to resume.
                told_state = capture_state
                await ws.send_json({"type": "capture_state", "state": capture_state})
            if capture_state != "LIVE" or muted or device_muted or stream_cut:
                continue
            # Late delivery must never publish what was captured during a pause or before the session.
            floor = max(capture_floor, state.live_since.get(session_id, 0.0))
            if started_epoch_ms + frame_ms < floor:
                continue
            frame_end_ms = frame_ms + packet.sample_count / 16
            # Replayed after a reconnect, but the previous socket had delivered it. Compared at mid-frame:
            # two sockets estimate the clock offset slightly differently.
            if frame_ms + packet.sample_count / 32 <= forwarded.get(device_id, -1.0):
                continue
            if previous_end is not None:
                hole_start = max(previous_end, floor - started_epoch_ms)
                previous_end = None
                if frame_ms - hole_start >= SOCKET_DOWN_MIN_MS:
                    await audio_gap(ws, session_id, device_id, "socket_down", hole_start, frame_ms)
            if me.link and not me.link.alive:
                # Detected before queueing audio into a dead socket, then reopened with a fresh hello.
                lost_ms = me.link.queue.qsize() * packet.sample_count / 16
                await disconnect_gpu()
                await audio_gap(
                    ws,
                    session_id,
                    device_id,
                    "gpu_transport_lost",
                    frame_ms - lost_ms,
                    frame_ms + packet.sample_count / 16,
                )
            if me.link and adopted:
                # The worker's view of this stream is the previous socket's: unmute it, then the
                # discontinuity gives it a fresh tracker and this socket's anchor, as a hello would.
                adopted = False
                if me.link.muted:
                    me.link.control({"type": "unmute"})
                    me.link.muted = False
                me.link.control({
                    "type": "alignment", "anchor_sample": packet.sample_index, "anchor_ms": frame_ms,
                    "sample_period_ms": timeline.sample_period_ms, "discontinuity": True, "clock_delta_ms": 0.0,
                    "alignment_uncertainty_ms": min(clock.uncertainty_ms, 250),
                })
                await mark_connected(me.link)
            if me.link is None:
                adopted = False
                gpu_ws = None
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
                            # The worker bounds this field: a congested probe must not refuse the stream.
                            "alignment_uncertainty_ms": min(clock.uncertainty_ms, 250),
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
                    me.link = WorkerLink(gpu_ws, session_id, MAX_QUEUED_FRAMES + RESERVED_CONTROL_FRAMES,
                                         mode=ack.get("mode"), models=ack.get("models"))
                    await mark_connected(me.link)
                except (OSError, TimeoutError, websockets.WebSocketException, ValueError, httpx.HTTPError):
                    await disconnect_gpu()
                    if gpu_ws:
                        with contextlib.suppress(Exception):
                            await gpu_ws.close()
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
            assert me.link is not None
            if over_budget or me.link.queue.qsize() >= MAX_QUEUED_FRAMES:
                # One gap per episode: a ledger write per dropped frame would stall this very loop.
                if drop_start_ms is None:
                    drop_start_ms = frame_ms
                    await ws.send_json({"type": "flow_control", "action": "drop",
                                        "buffer_ms": MAX_QUEUED_FRAMES * 20})
                drop_end_ms = frame_end_ms
                if drop_end_ms - drop_start_ms >= BACKPRESSURE_REPORT_MS:
                    await report_drops()
            else:
                await report_drops()
                me.link.queue.put_nowait(raw)
                forwarded[device_id] = frame_end_ms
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
                await ws.send_json({"type": "ack", "sequence": packet.sequence,
                                    "queue_depth": me.link.queue.qsize() if me.link else 0})
    except asyncio.CancelledError:
        if not me.superseded:
            raise
    except (WebSocketDisconnect, RuntimeError):
        pass
    except (RetryStream, websockets.WebSocketException, httpx.HTTPError, OSError) as error:
        # Network or worker trouble, not a refusal: the client reconnects by itself. TimeoutError is an
        # OSError. Only fixed diagnostics: never log audio, auth tickets or ASR text.
        reason = str(error) if isinstance(error, RetryStream) else type(error).__name__
        logging.getLogger(__name__).warning("Audio transport interrupted: %s", reason)
        with contextlib.suppress(Exception):
            await ws.close(1013)
    except (ValueError, KeyError, TypeError, HTTPException) as error:
        # Real refusals only (consent, access, malformed protocol): 4400 stops the capture for good.
        safe_reasons = {"invalid sync RTT", "anchor precedes received audio", "audio before clock anchor",
                        "duplicate or reordered sequence", "reordered samples", "clock not synchronized"}
        reason = str(error) if isinstance(error, ValueError) and str(error) in safe_reasons else type(error).__name__
        logging.getLogger(__name__).warning("Audio transport rejected: %s", reason)
        keep_link = False
        with contextlib.suppress(Exception):
            await ws.send_json(
                {"type": "error", "detail": "Flux invalide, consentement retiré ou accès révoqué"}
            )
            await ws.close(4400)
    finally:
        # Before any await: the device is free for a reconnection from here on, whatever is left to do.
        link = None
        if not me.superseded:
            del state.audio_holders[device_id]
            state.audio_devices.discard(device_id)
            state.audio_clients.pop(device_id, None)
            link, me.link = me.link, None
            playing = state.session_states.get(session_id, capture_state) in {"LIVE", "PAUSED"}
            if link and keep_link and playing and link.alive:
                park(state, device_id, link, config.worker_flush_timeout_seconds)
                link = None
        with contextlib.suppress(Exception):
            await report_drops()
        with contextlib.suppress(Exception):
            await save_retained_audio()
        if not me.superseded:
            if muted or device_muted:
                forwarded.pop(device_id, None)  # a deliberate silence is not a hole in the capture
            # Whichever socket finishes last: only the one that still answers for the device writes.
            async with ws.app.state.db.sessions() as db:
                device = await db.get(m.CaptureDevice, device_id)
                if device and device_id not in state.audio_holders:
                    if device.status not in {"SUSPENDED", "REGISTERED"}:
                        device.status = "DISCONNECTED"
                    await append_event(
                        db,
                        session_id,
                        "device.disconnected",
                        {"device_id": device_id},
                        f"disconnected:{secret()}",
                    )
                    await roster_changed(db, session_id)
                    await db.commit()
        if link:
            await link.finish(config.worker_flush_timeout_seconds)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(ws.close(), 2)  # a superseded peer may be gone for good
