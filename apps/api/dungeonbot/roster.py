"""Lobby roster: one member per person, however many connections that person has.

A member is a seat (claimed or still free), or an active participant without a seat, such as the lobby
owner: they can be written to, but they are no speaker until they take a seat through the table link
(the worker's roster stays seats only, see realtime.session_roster). Such a row has the synthetic
seat id "p-<person id>"; its sheet lives in settings_json["person_sheets"].

`online`, `clients` and `mic` are derived, never stored: events sockets are counted here, audio sockets are
in app.state.audio_devices. Both live in memory, the API being a single process. `added` marks a companion
sitting at someone else's device, `host` being that person's name.
"""
from collections import Counter
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field
from sqlalchemy import select

from . import models as m
from .domain import (
    INITIATIVE_BONUS_LIMIT,
    MANAGERS,
    SAVE_KEYS,
    cut_streams,
    live_voices,
    lock_session,
    merged_saves,
    roster_changed,
    seat_mode,
    session_access,
    table_seats,
)
from .routes import DB, Actor
from .schemas import Input
from .seats import sync_character

router = APIRouter(prefix="/api/v1")

PERSON_ROW = "p-"
MAX_NPCS = 50


def client_kind(user_agent: str | None) -> Literal["phone", "pc"]:
    """A desktop browser is a PC. Anything else is a phone: its browser, or the socket of the Android app."""
    agent = user_agent or ""
    desktop = any(mark in agent for mark in ("Windows NT", "Macintosh", "X11"))
    return "pc" if desktop and not any(mark in agent for mark in ("Mobi", "Android")) else "phone"


class Presence:
    """Open events sockets per session and person."""

    def __init__(self):
        self.sessions: dict[str, Counter[str]] = {}
        self.clients: dict[str, Counter[tuple[str, str]]] = {}

    def join(self, session_id: str, person_id: str, client: str = "phone") -> bool:
        """True when this person just came online."""
        people = self.sessions.setdefault(session_id, Counter())
        people[person_id] += 1
        self.clients.setdefault(session_id, Counter())[person_id, client] += 1
        return people[person_id] == 1

    def leave(self, session_id: str, person_id: str, client: str = "phone") -> bool:
        """True when this person just went offline."""
        people = self.sessions.get(session_id)
        if people is None or not people[person_id]:
            return False
        people[person_id] -= 1
        kinds = self.clients[session_id]
        kinds[person_id, client] -= 1
        if kinds[person_id, client] <= 0:
            del kinds[person_id, client]
        if people[person_id]:
            return False
        del people[person_id]
        if not people:
            del self.sessions[session_id]
            del self.clients[session_id]
        return True

    def online(self, session_id: str) -> set[str]:
        return set(self.sessions.get(session_id, ()))

    def client_kinds(self, session_id: str) -> dict[str, set[str]]:
        kinds: dict[str, set[str]] = {}
        for person_id, client in self.clients.get(session_id, ()):
            kinds.setdefault(person_id, set()).add(client)
        return kinds


def speaking_person(session, actor) -> str:
    """Who this browser is in the lobby: its own seat, else the persona its account took back (an
    account keeps its login, so it speaks as that persona), else its own person. A companion added
    to the phone does not count: the phone keeps its identity."""
    seats = table_seats(session.settings_json)
    if any(seat.get("person_id") == actor.person.id for seat in seats):
        return actor.person.id
    taken = next((seat for seat in seats if seat.get("phone_holder") == actor.person.id
                  and seat.get("holder_speaks_as") and seat.get("person_id")), None)
    return taken["person_id"] if taken else actor.person.id


def audience(session, actor) -> set[str]:
    """The people this browser reads for: itself and the companions sitting at the same phone."""
    return {actor.person.id} | {seat["person_id"] for seat in table_seats(session.settings_json)
                                if seat.get("phone_holder") == actor.person.id and seat.get("person_id")}


def person_sheet(session, person_id: str) -> dict:
    sheet = (session.settings_json.get("person_sheets") or {}).get(person_id)
    return dict(sheet) if isinstance(sheet, dict) else {}


def save_person_sheet(session, person_id: str, sheet: dict):
    sheets = dict(session.settings_json.get("person_sheets") or {})
    sheets[person_id] = sheet
    session.settings_json = {**session.settings_json, "person_sheets": sheets}


def npcs_of(session, person_id: str) -> list[dict]:
    """Copies: editing the stored dicts in place would leave the JSON column looking unchanged."""
    seat = next((seat for seat in table_seats(session.settings_json) if seat.get("person_id") == person_id), None)
    npcs = seat.get("npcs") if seat is not None else person_sheet(session, person_id).get("npcs")
    return [dict(npc) for npc in npcs or []]


def save_npcs(session, person_id: str, npcs: list[dict]):
    seats = table_seats(session.settings_json)
    seat = next((seat for seat in seats if seat.get("person_id") == person_id), None)
    if seat is not None:
        seat["npcs"] = npcs
        session.settings_json = {**session.settings_json, "table_seats": seats}
    else:
        save_person_sheet(session, person_id, {**person_sheet(session, person_id), "npcs": npcs})


async def live_streams(db, app, session, participants: dict[str, str]) -> dict[str, list[dict]]:
    """person id -> the audio sockets open right now. A device counts for its owner and its declared group."""
    live = app.state.audio_devices
    devices = [device for device in (await db.scalars(select(m.CaptureDevice).where(
        m.CaptureDevice.session_id == session.id))).all() if device.id in live]
    if not devices:
        return {}
    groups = (await db.execute(select(m.CaptureDevicePerson.device_id, m.CaptureDevicePerson.participant_id).where(
        m.CaptureDevicePerson.device_id.in_([device.id for device in devices])))).all()
    cut = cut_streams(session.settings_json)
    streams: dict[str, list[dict]] = {}
    for device in devices:
        state = "cut" if device.id in cut else "muted" if device.status == "MUTED" else "on"
        stream = {"device_id": device.id, "client": app.state.audio_clients.get(device.id, "phone"), "state": state}
        linked = {device.owner_participant_id} | {row[1] for row in groups if row[0] == device.id}
        for participant_id in linked:
            if person_id := participants.get(participant_id):
                streams.setdefault(person_id, []).append(stream)
    return streams


def mic_state(streams: list[dict]) -> str:
    """One device still recording wins over the others."""
    return max((stream["state"] for stream in streams), key=("muted", "cut", "on").index, default="off")


def shown_saves(saves) -> dict[str, int | None] | None:
    if not isinstance(saves, dict) or not any(saves.get(key) is not None for key in SAVE_KEYS):
        return None
    return {key: saves.get(key) for key in SAVE_KEYS}


def clean_npcs(npcs) -> list[dict]:
    return [{"id": str(npc.get("id")), "name": str(npc.get("name")),
             "initiative_bonus": int(npc.get("initiative_bonus") or 0)}
            for npc in npcs or [] if isinstance(npc, dict) and npc.get("name")]


async def roster_members(db, app, session) -> list[dict]:
    rows = (await db.execute(
        select(m.SessionParticipant, m.Person)
        .join(m.Person, m.Person.id == m.SessionParticipant.person_id)
        .where(m.SessionParticipant.session_id == session.id, m.SessionParticipant.left_at.is_(None))
    )).all()
    people = {person.id: (participant, person) for participant, person in rows}
    campaign_managers = set((await db.scalars(select(m.CampaignMembership.user_id).where(
        m.CampaignMembership.campaign_id == session.campaign_id, m.CampaignMembership.role.in_(MANAGERS)))).all())
    managers = {person.id for participant, person in rows
                if participant.role in MANAGERS or person.user_id in campaign_managers}
    seats = table_seats(session.settings_json)
    voices = await live_voices(db, [*people, *(seat.get("person_id") for seat in seats)])
    online = app.state.presence.online(session.id)
    kinds = app.state.presence.client_kinds(session.id)
    streams = await live_streams(db, app, session, {row[0].id: person_id for person_id, row in people.items()})
    members = []
    for seat in seats:
        person_id, holder = seat.get("person_id"), seat.get("phone_holder")
        taken_by = holder if seat.get("holder_speaks_as") else None
        added = bool(holder and not taken_by)
        host = next((str(other.get("player")) for other in seats if other.get("person_id") == holder), None) \
            or (people[holder][1].display_name if holder in people else None)
        own_streams = streams.get(person_id or "") or streams.get(holder or "") or []  # a companion uses the holder's phone
        members.append({
            "seat_id": seat["id"], "person_id": person_id, "player": seat.get("player"),
            "character": seat.get("character"), "role": "gm" if seat.get("role") == "gm" else "player",
            "is_manager": person_id in managers or taken_by in managers,
            "online": person_id in online or holder in online,
            "clients": sorted(kinds.get(person_id or "", set()) | kinds.get(holder or "", set())),
            "added": added, "host": host if added else None,
            "mic": mic_state(own_streams), "streams": own_streams,
            "initiative_bonus": int(seat.get("initiative_bonus") or 0),
            "npcs": clean_npcs(seat.get("npcs")), "saves": shown_saves(seat.get("saves")),
            "voice_ready": person_id in voices,
        })
    seated = {seat.get("person_id") for seat in seats}
    speaking_as = {seat.get("phone_holder") for seat in seats if seat.get("holder_speaks_as")}
    # At a table the GM is a seat: running the lobby does not make someone its GM.
    gm_seated = seat_mode(session.settings_json) or any(seat.get("role") == "gm" for seat in seats)
    for person_id, (participant, person) in people.items():
        if person_id in seated or person_id in speaking_as:
            continue  # an account speaking as a persona already appears as that persona
        sheet = person_sheet(session, person_id)
        character = await db.get(m.Character, participant.character_id) if participant.character_id else None
        members.append({
            "seat_id": PERSON_ROW + person_id, "person_id": person_id, "player": person.display_name,
            "character": sheet.get("character") or (character.name if character else None),
            "role": sheet.get("role") or ("gm" if person_id in managers and not gm_seated else "player"),
            "is_manager": person_id in managers, "online": person_id in online,
            "clients": sorted(kinds.get(person_id, set())), "added": False, "host": None,
            "mic": mic_state(streams.get(person_id, [])), "streams": streams.get(person_id, []),
            "initiative_bonus": int(sheet.get("initiative_bonus") or 0),
            "npcs": clean_npcs(sheet.get("npcs")), "saves": shown_saves(sheet.get("saves")),
            "voice_ready": person_id in voices,
        })
    return members


def members_for(members: list[dict], session, actor, manager: bool) -> list[dict]:
    """What this browser may read: saves and NPCs are private to the sheet's owner (companions of the
    phone included), the GM and the managers. NPC names reach the table through /init only. Stream ids
    only serve the manager, who can cut them."""
    own = audience(session, actor)
    if not manager:
        members = [{**member, "streams": []} for member in members]
    if manager or any(member["person_id"] in own and member["role"] == "gm" for member in members):
        return members
    return [member if member["person_id"] in own else {**member, "npcs": [], "saves": None} for member in members]


@router.get("/sessions/{session_id}/roster")
async def get_roster(session_id: UUID, request: Request, db: DB, actor: Actor):
    session, _, manager = await session_access(db, str(session_id), actor)
    return {"members": members_for(await roster_members(db, request.app, session), session, actor, manager),
            "me": speaking_person(session, actor), "manager": manager}


class NpcInput(Input):
    id: str | None = Field(None, min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=100)
    initiative_bonus: int = Field(0, ge=-INITIATIVE_BONUS_LIMIT, le=INITIATIVE_BONUS_LIMIT)


class MemberEdit(Input):
    player: str | None = Field(None, min_length=1, max_length=100)
    character: str | None = Field(None, max_length=100)
    initiative_bonus: int | None = Field(None, ge=-INITIATIVE_BONUS_LIMIT, le=INITIATIVE_BONUS_LIMIT)
    role: Literal["gm", "player"] | None = None
    npcs: list[NpcInput] | None = Field(None, max_length=MAX_NPCS)
    # Checked in merged_saves: "str" and "int" cannot be model fields, and the detail must stay French.
    saves: dict[str, Any] | None = None


def stored_npcs(npcs: list[NpcInput]) -> list[dict]:
    """The full list as sent: an entry without an id is a new NPC."""
    seen: set[str] = set()
    stored = []
    for npc in npcs:
        identifier = npc.id if npc.id and npc.id not in seen else uuid4().hex[:12]
        seen.add(identifier)
        stored.append({"id": identifier, "name": " ".join(npc.name.split()), "initiative_bonus": npc.initiative_bonus})
    return stored


async def edit_seat(db, session, seats, seat, data: MemberEdit):
    fields = data.model_fields_set
    if "player" in fields and data.player:
        name = " ".join(data.player.split())
        if any(other is not seat and str(other.get("player", "")).casefold() == name.casefold() for other in seats):
            raise HTTPException(409, "Ce nom est déjà à la table")
        seat["player"] = name
        person = await db.get(m.Person, seat["person_id"]) if seat.get("person_id") else None
        if person is not None:
            person.display_name = name
    if "character" in fields:
        seat["character"] = " ".join((data.character or "").split()) or None
        if seat.get("person_id"):
            await sync_character(db, session, seat)
    if data.initiative_bonus is not None:
        seat["initiative_bonus"] = data.initiative_bonus
    if data.role is not None:
        if data.role == "gm" and any(other is not seat and other.get("role") == "gm" for other in seats):
            raise HTTPException(409, "Il y a déjà un MJ à cette table")
        seat["role"] = data.role
    if data.npcs is not None:
        seat["npcs"] = stored_npcs(data.npcs)
    if "saves" in fields:
        seat["saves"] = merged_saves(seat.get("saves"), data.saves)
    session.settings_json = {**session.settings_json, "table_seats": seats}


async def edit_person_row(db, session, person_id: str, data: MemberEdit):
    person = await db.get(m.Person, person_id)
    sheet = person_sheet(session, person_id)
    fields = data.model_fields_set
    if "player" in fields and data.player and person is not None:
        person.display_name = " ".join(data.player.split())
    if "character" in fields:
        sheet["character"] = " ".join((data.character or "").split()) or None
    if data.initiative_bonus is not None:
        sheet["initiative_bonus"] = data.initiative_bonus
    if data.role is not None:
        sheet["role"] = data.role
    if data.npcs is not None:
        sheet["npcs"] = stored_npcs(data.npcs)
    if "saves" in fields:
        sheet["saves"] = merged_saves(sheet.get("saves"), data.saves)
    save_person_sheet(session, person_id, sheet)


@router.patch("/sessions/{session_id}/roster/{seat_id}")
async def edit_member(session_id: UUID, seat_id: str, data: MemberEdit, request: Request, db: DB, actor: Actor):
    _, _, manager = await session_access(db, str(session_id), actor)
    session = await lock_session(db, str(session_id))
    seats = table_seats(session.settings_json)
    seat = next((seat for seat in seats if seat["id"] == seat_id), None)
    if seat is not None:
        if not manager and actor.person.id not in {seat.get("person_id"), seat.get("phone_holder")}:
            raise HTTPException(403, "Modification interdite")
        await edit_seat(db, session, seats, seat, data)
    else:
        person_id = seat_id.removeprefix(PERSON_ROW)
        member = seat_id.startswith(PERSON_ROW) and await db.scalar(select(m.SessionParticipant.id).where(
            m.SessionParticipant.session_id == session.id, m.SessionParticipant.person_id == person_id,
            m.SessionParticipant.left_at.is_(None)))
        if not member:
            raise HTTPException(404, "Place introuvable")
        if not manager and actor.person.id != person_id:
            raise HTTPException(403, "Modification interdite")
        await edit_person_row(db, session, person_id, data)
    session.version += 1
    await roster_changed(db, session.id)
    await db.commit()
    members = members_for(await roster_members(db, request.app, session), session, actor, manager)
    return next(row for row in members if row["seat_id"] == seat_id)
