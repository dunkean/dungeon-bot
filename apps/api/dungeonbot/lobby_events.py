"""Lobby events as system lines in everyone's chat: people coming and going, microphones, session status.

Derived like the roster: a loop compares what is true now with what was last said, and speaks once a change
has settled. A phone reconnecting within the grace period therefore says nothing, and no code path has to
remember to announce anything. What was said lives in memory, the API being a single process: after a
restart the first look at a lobby is its baseline. A stream cut by the organiser is announced by the request
itself, because the person's other microphone may hide it from the merged state.
"""
import asyncio
import contextlib
from typing import Any
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError

from . import models as m
from .chat import person_name, post_message
from .domain import append_event, cut_streams, lock_session, roster_changed, session_access
from .roster import roster_members
from .routes import DB, Actor
from .schemas import Input
from .security import secret

router = APIRouter(prefix="/api/v1")

TICK_SECONDS = 1.0
SETTLE_SECONDS = 2.0
# A socket lost for a moment must stay silent: phones lose them all the time.
OFFLINE_SETTLE_SECONDS = 20.0
MIC_OFF_SETTLE_SECONDS = 10.0
COMPUTE_LOST_SETTLE_SECONDS = 8.0
MEMBER_DEFAULTS = {"online": False, "mic": "off", "voice": False}
CLIENT_LABELS = {"phone": "téléphone", "pc": "PC"}


def compute_connected(app, session_id: str) -> bool:
    try:
        app.state.hosts.get(session_id)
    except httpx.HTTPError:
        return False
    return True


def lobby_state(app, session, members: list[dict]) -> dict[str, Any]:
    state: dict[str, Any] = {
        "status": "ENDED" if session.status == "STOPPING" else session.status,
        "calibration": bool(app.state.table_calibration.get(session.id, {}).get("active")),
    }
    if session.settings_json.get("compute_mode") == "local_host":
        state["compute"] = compute_connected(app, session.id)
    for member in members:
        if person_id := member["person_id"]:
            state[f"online:{person_id}"] = member["online"]
            state[f"mic:{person_id}"] = member["mic"]
            state[f"voice:{person_id}"] = member["voice_ready"]
    return state


def settle_seconds(key: str, value: Any) -> float:
    if key == "status":
        return 0.0
    if key.startswith("online:") and not value:
        return OFFLINE_SETTLE_SECONDS
    if key.startswith("mic:") and value == "off":
        return MIC_OFF_SETTLE_SECONDS
    if key == "compute" and not value:
        return COMPUTE_LOST_SETTLE_SECONDS
    return SETTLE_SECONDS


def status_line(before: str | None, after: str) -> str | None:
    if after == "LIVE":
        return "Partie reprise" if before == "PAUSED" else "Partie lancée"
    if after == "PAUSED":
        return "Partie en pause : rien n'est enregistré"
    if after == "ENDED":
        return "Partie arrêtée"
    return "Partie rouverte" if after == "READY" and before == "ENDED" else None


def member_line(field: str, before: Any, after: Any, member: dict) -> str | None:
    name = member["player"]
    if field == "online":
        if not after:
            return f"{name} quitte la table"
        host = f" (sur l'appareil de {member['host']})" if member.get("host") else ""
        return f"{name} rejoint la table{host}"
    if field == "voice":
        return f"Empreinte vocale de {name} enregistrée" if after else None
    if "cut" in {before, after}:
        return None  # said by the request that cut or restored the stream
    return {"on": f"Micro de {name} activé", "muted": f"Micro de {name} en pause",
            "off": f"Micro de {name} éteint"}[after]


def event_line(key: str, before: Any, after: Any, people: dict[str, dict]) -> tuple[str | None, str | None]:
    """The text of a settled change, and the person it names (the line goes with them on erasure)."""
    if key == "status":
        return status_line(before, after), None
    if key == "compute":
        return ("Calcul connecté" if after else "Calcul déconnecté : transcription interrompue"), None
    if key == "calibration":
        return ("Tour de calibration lancé" if after else "Tour de calibration terminé"), None
    field, _, person_id = key.partition(":")
    return member_line(field, before, after, people[person_id]), person_id


class LobbyWatch:
    def __init__(self):
        self.said: dict[str, dict[str, Any]] = {}  # session id -> key -> value last announced
        self.waiting: dict[str, dict[str, tuple[Any, float]]] = {}  # key -> (new value, seen since)

    def settled(self, session_id: str, state: dict[str, Any], at: float) -> list[tuple[str, Any, Any]]:
        """Changes that held long enough, as (key, before, after)."""
        said = self.said.get(session_id)
        if said is None:
            self.said[session_id] = dict(state)
            self.waiting[session_id] = {}
            return []
        waiting = self.waiting[session_id]
        for key in [key for key in said if key not in state]:
            del said[key]  # the seat was freed or the person erased: nobody left to name
            waiting.pop(key, None)
        changes = []
        for key, value in state.items():
            before = said.setdefault(key, MEMBER_DEFAULTS.get(key.partition(":")[0], value))
            if value == before:
                waiting.pop(key, None)
                continue
            if key not in waiting or waiting[key][0] != value:
                waiting[key] = (value, at)
            if at - waiting[key][1] >= settle_seconds(key, value):
                del waiting[key]
                said[key] = value
                changes.append((key, before, value))
        return changes

    def sessions(self, app) -> set[str]:
        return set(app.state.presence.sessions) | {session_id for session_id, keys in self.waiting.items() if keys}

    async def tick(self, app, at: float) -> None:
        for session_id in self.sessions(app):
            async with app.state.db.sessions() as db:
                session = await db.get(m.Session, session_id)
                if session is None:
                    self.said.pop(session_id, None)
                    self.waiting.pop(session_id, None)
                    continue
                members = await roster_members(db, app, session)
                people = {member["person_id"]: member for member in members if member["person_id"]}
                changes = self.settled(session_id, lobby_state(app, session, members), at)
                lines = [event_line(key, before, after, people) for key, before, after in changes]
                for text, person_id in lines:
                    if text:
                        await post_message(db, session_id, kind="system", body=text, about_person_id=person_id)
                await db.commit()


async def lobby_watch_loop(app):
    watch = LobbyWatch()
    loop = asyncio.get_running_loop()
    while True:
        # A chat line is never worth the loop: a database hiccup is retried at the next tick.
        with contextlib.suppress(SQLAlchemyError, HTTPException):
            await watch.tick(app, loop.time())
        await asyncio.sleep(TICK_SECONDS)


class StreamCut(Input):
    cut: bool


@router.post("/sessions/{session_id}/devices/{device_id}/cut")
async def cut_stream(session_id: UUID, device_id: UUID, data: StreamCut, request: Request, db: DB, actor: Actor):
    """Stop or restore a stream on the server, for tests. The phone keeps its microphone open and keeps
    sending: its frames are dropped on arrival, so nothing of it reaches the worker or the archive."""
    await session_access(db, str(session_id), actor, True)
    session = await lock_session(db, str(session_id))
    device = await db.get(m.CaptureDevice, str(device_id))
    if device is None or device.session_id != session.id:
        raise HTTPException(404, "Microphone introuvable")
    cut = cut_streams(session.settings_json)
    if data.cut != (device.id in cut):
        cut = cut | {device.id} if data.cut else cut - {device.id}
        session.settings_json = {**session.settings_json, "cut_streams": sorted(cut)}
        session.version += 1
        owner = await db.get(m.SessionParticipant, device.owner_participant_id)
        person_id = owner.person_id if owner else None
        name = (await person_name(db, session, person_id) if person_id else None) or device.name
        client = CLIENT_LABELS[request.app.state.audio_clients.get(device.id, "phone")]
        await append_event(db, session.id, "device.cut" if data.cut else "device.restored", {"device_id": device.id},
                           f"cut:{secret()}")
        await post_message(db, session.id, kind="system", about_person_id=person_id,
                           body=f"Flux de {name} ({client}) {'coupé' if data.cut else 'rétabli'} par l'organisateur")
        await roster_changed(db, session.id)
    await db.commit()
    return {"id": device.id, "cut": data.cut}

