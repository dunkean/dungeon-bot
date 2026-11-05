"""Prepared table seats: the lobby owner lists the players (name, character, GM seat) and shows one
table link (QR on the table PC). Each phone opens it, picks a free seat, gives its consents, records
its voiceprint, and can add more players sitting by the same phone ("companions") before entering.

Storage: session.settings_json["table_seats"] (list of seats) and ["seat_link"] (encrypted bearer
token of the table link, so the owner's screen can show the QR again). A seat claimed on a phone
gets an ephemeral Person. A valid table link is enough to take back any guest persona, even one held
by another phone: that adds a connection. A persona may be connected from several devices at once,
each with its own microphone, all feeding the same person (voice, consents).
Seat mode = the lobby has seats: only seated people are recorded, calibrated and attributed, and
the generic invitations are refused (unknown people are blocked).
"""
import secrets
from datetime import timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import Field
from sqlalchemy import select

from . import models as m
from .consent_checks import consent_active
from .domain import (
    INITIATIVE_BONUS_LIMIT,
    MANAGERS,
    MAX_SEATS,
    append_event,
    live_voices,
    lock_session,
    merged_saves,
    public_seat,
    roster_changed,
    session_access,
    table_seats,
)
from .routes import CONSENT_TEXT, DB, Actor, cipher, person_json
from .schemas import Input
from .security import authenticate, aware, create_auth, digest, now, secret

router = APIRouter(prefix="/api/v1")

LINK_HOURS = 24 * 7


class SeatInput(Input):
    id: str | None = Field(None, max_length=40)
    player: str = Field(min_length=1, max_length=100)
    character: str | None = Field(None, max_length=100)
    role: Literal["player", "gm"] = "player"


class SeatsUpdate(Input):
    seats: list[SeatInput] = Field(default_factory=list, max_length=MAX_SEATS)


def required_scopes(session) -> list[str]:
    """Consents a seated person must give on the phone (voiceprint: the onboarding is mandatory)."""
    settings = session.settings_json or {}
    return ["capture", "voiceprint"] + (["session_audio"] if settings.get("retain_audio") else []) + (
        ["remote_llm"] if settings.get("remote_llm_opt_in") else [])


async def seat_status(db, session) -> list[dict]:
    """Public seats + live progress (voiceprint, microphone) for the owner's screen and the phones."""
    seats = table_seats(session.settings_json)
    voices = await live_voices(db, [seat.get("person_id") for seat in seats])
    rows = []
    for seat in seats:
        shown = public_seat(seat)
        shown["voice_ready"] = shown["voice_enrolled"] = seat.get("person_id") in voices
        shown["phone_holder"] = seat.get("phone_holder")
        rows.append(shown)
    return rows


# --------------------------------------------------------------------------------------------------
# owner side
# --------------------------------------------------------------------------------------------------
@router.get("/sessions/{session_id}/seats")
async def get_seats(session_id: UUID, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, True)
    return {"seats": await seat_status(db, session), "link": bool((session.settings_json or {}).get("seat_link"))}


@router.put("/sessions/{session_id}/seats")
async def put_seats(session_id: UUID, data: SeatsUpdate, db: DB, actor: Actor):
    await session_access(db, str(session_id), actor, True)
    session = await lock_session(db, str(session_id))
    if session.status in {"STOPPING", "ENDED"}:
        raise HTTPException(409, "Cette partie est terminée")
    if sum(1 for seat in data.seats if seat.role == "gm") > 1:
        raise HTTPException(422, "Un seul meneur de jeu")
    old = {seat["id"]: seat for seat in table_seats(session.settings_json)}
    seats, kept = [], set()
    for entry in data.seats:
        seat = dict(old.get(entry.id or "", {})) or {"id": uuid4().hex[:12]}
        seat.update(player=entry.player, character=entry.character or None, role=entry.role)
        kept.add(seat["id"])
        seats.append(seat)
        if seat.get("person_id"):
            # Renaming a claimed seat renames the person / character shown in the transcript.
            person = await db.get(m.Person, seat["person_id"])
            if person is not None:
                person.display_name = entry.player
            await sync_character(db, session, seat)
    for seat_id, seat in old.items():
        if seat_id not in kept and seat.get("participant_id"):
            await release_participant(db, session, seat)
    session.settings_json = {**session.settings_json, "table_seats": seats}
    session.version += 1
    await append_event(db, session.id, "participant.updated", {"seats": len(seats)}, f"seats:{secret()}")
    await roster_changed(db, session.id)
    await db.commit()
    return {"seats": await seat_status(db, session)}


async def sync_character(db, session, seat):
    participant = await db.get(m.SessionParticipant, seat.get("participant_id")) if seat.get("participant_id") else None
    if participant is None:
        return
    name = seat.get("character")
    character = await db.get(m.Character, participant.character_id) if participant.character_id else None
    if name and character is not None:
        character.name = name
    elif name:
        character = m.Character(campaign_id=session.campaign_id, name=name, owner_person_id=seat["person_id"])
        db.add(character)
        await db.flush()
        participant.character_id = character.id
    else:
        participant.character_id = None


async def release_participant(db, session, seat):
    participant = await db.get(m.SessionParticipant, seat["participant_id"])
    if participant is not None and participant.role in MANAGERS:
        # A manager leaving the table stays in the lobby they run: back to not being a player.
        participant.is_player, participant.character_id = False, None
    elif participant is not None and participant.left_at is None:
        participant.left_at = now()
    for key in ("person_id", "participant_id", "claimed_at", "resume_hash", "phone_holder", "holder_speaks_as"):
        seat.pop(key, None)


@router.post("/sessions/{session_id}/seats/{seat_id}/release")
async def release_seat(session_id: UUID, seat_id: str, db: DB, actor: Actor):
    """Free a seat (wrong player on it, phone lost): the person leaves the lobby."""
    await session_access(db, str(session_id), actor, True)
    session = await lock_session(db, str(session_id))
    seats = table_seats(session.settings_json)
    seat = next((seat for seat in seats if seat["id"] == seat_id), None)
    if seat is None:
        raise HTTPException(404, "Place introuvable")
    if seat.get("participant_id"):
        await release_participant(db, session, seat)
    session.settings_json = {**session.settings_json, "table_seats": seats}
    session.version += 1
    await append_event(db, session.id, "participant.updated", {"seat": seat_id}, f"seat-release:{secret()}")
    await roster_changed(db, session.id)
    await db.commit()
    return {"seats": await seat_status(db, session)}


@router.post("/sessions/{session_id}/seats/{seat_id}/leave")
async def leave_seat(session_id: UUID, seat_id: str, request: Request, response: Response, db: DB, actor: Actor):
    """This connection stops being this persona. Voice profiles and consents are never touched.

    - a seat held for the caller (companion, or a guest persona an account took back): it is let go,
      and the persona stays seated with its voice, for anyone to take back;
    - the seat of an account: it is freed, the account stays in the lobby with its rights, no longer
      a speaker, and keeps its voice for its next seat;
    - a guest's own seat: only this device disconnects, the persona stays seated with its voice.
    """
    await session_access(db, str(session_id), actor)
    session = await lock_session(db, str(session_id))
    seats = table_seats(session.settings_json)
    seat = next((seat for seat in seats if seat["id"] == seat_id), None)
    if seat is None:
        raise HTTPException(404, "Place introuvable")
    if seat.get("phone_holder") == actor.person.id:
        seat.pop("phone_holder")
        seat.pop("holder_speaks_as", None)
    elif seat.get("person_id") != actor.person.id:
        raise HTTPException(403, "Cette place n'est pas la vôtre")
    elif actor.user:
        await release_participant(db, session, seat)
        if seat.get("typed"):
            seats = [other for other in seats if other["id"] != seat_id]
    else:
        await db.delete(actor.auth)
        for cookie in ("db_session", "db_csrf"):
            response.delete_cookie(cookie, path="/", secure=request.app.state.config.cookie_secure, samesite="strict")
    session.settings_json = {**session.settings_json, "table_seats": seats}
    session.version += 1
    await roster_changed(db, session.id)
    await db.commit()
    return {"left": True}


@router.post("/sessions/{session_id}/seat-link")
async def seat_link(session_id: UUID, request: Request, db: DB, actor: Actor, renew: bool = False):
    """The table link (QR on the table PC). Kept encrypted so the owner's screen can show it again."""
    await session_access(db, str(session_id), actor, True)
    session = await lock_session(db, str(session_id))
    if session.status in {"STOPPING", "ENDED"}:
        raise HTTPException(409, "Cette partie est terminée")
    result = await ensure_seat_link(db, request, session, renew)
    await db.commit()
    return result


async def ensure_seat_link(db, request, session, renew=False) -> dict:
    stored = (session.settings_json or {}).get("seat_link") or {}
    invitation = await db.get(m.Invitation, stored.get("invitation_id")) if stored.get("invitation_id") else None
    usable = (invitation is not None and not invitation.revoked_at and aware(invitation.expires_at) > now())
    if usable and not renew:
        token = cipher(request).decrypt(stored["ct"].encode()).decode()
    else:
        if invitation is not None and not invitation.revoked_at:
            invitation.revoked_at = now()
        token = secrets.token_urlsafe(15)
        invitation = m.Invitation(session_id=session.id, token_hash=digest(token),
                                  expires_at=now() + timedelta(hours=LINK_HOURS), max_uses=1000)
        db.add(invitation)
        await db.flush()
        session.settings_json = {**session.settings_json, "seat_link": {
            "invitation_id": invitation.id, "ct": cipher(request).encrypt(token.encode()).decode()}}
    return {"url": f"{request.app.state.config.public_origin}/t#{token}",
            "expires_at": aware(invitation.expires_at).isoformat()}


# --------------------------------------------------------------------------------------------------
# admin magic link: the lobby owner's personal link (no password), opens the lobby signed in
# --------------------------------------------------------------------------------------------------
ADMIN_LINK_HOURS = 24 * 7


@router.post("/sessions/{session_id}/admin-link")
async def admin_link(session_id: UUID, request: Request, db: DB, actor: Actor):
    """Personal sign-in link for the lobby manager (several devices: phone + PC). Never share it."""
    await session_access(db, str(session_id), actor, True)
    if not actor.user:
        raise HTTPException(403, "Compte requis")
    session = await lock_session(db, str(session_id))
    token = secrets.token_urlsafe(24)
    links = [link for link in (session.settings_json or {}).get("admin_links", [])
             if link.get("expires_at", "") > now().isoformat()][-4:]
    links.append({"hash": digest(token), "user_id": actor.user.id,
                  "expires_at": (now() + timedelta(hours=ADMIN_LINK_HOURS)).isoformat()})
    session.settings_json = {**session.settings_json, "admin_links": links}
    await db.commit()
    return {"url": f"{request.app.state.config.public_origin}/a#{session.id}.{token}"}


class AdminRedeem(Input):
    session_id: UUID
    token: str = Field(min_length=10, max_length=100)


@router.post("/admin-link/redeem")
async def admin_redeem(data: AdminRedeem, request: Request, response: Response, db: DB):
    request.app.state.limiter.check(f"admin-link:{request.client.host if request.client else '?'}", 20, 300)
    session = await db.get(m.Session, str(data.session_id))
    links = (session.settings_json or {}).get("admin_links", []) if session else []
    link = next((link for link in links if secrets.compare_digest(link.get("hash", ""), digest(data.token))), None)
    if link is None or link.get("expires_at", "") <= now().isoformat():
        raise HTTPException(404, "Lien organisateur invalide ou expiré")
    user = await db.get(m.User, link["user_id"])
    person = await db.scalar(select(m.Person).where(m.Person.user_id == link["user_id"])) if user else None
    if not user or not user.is_active or not person:
        raise HTTPException(404, "Compte organisateur indisponible")
    await create_auth(db, response, request.app.state.config, person, user)
    await db.commit()
    return {"session_id": session.id, "person": person_json(person)}


# --------------------------------------------------------------------------------------------------
# phone side (table link)
# --------------------------------------------------------------------------------------------------
class TokenInput(Input):
    token: str = Field(min_length=10, max_length=100)


class ClaimInput(TokenInput):
    seat_id: str | None = Field(None, min_length=1, max_length=40)
    # Open table: no prepared seat, the player types their name and character.
    player: str | None = Field(None, min_length=1, max_length=100)
    character: str | None = Field(None, max_length=100)
    consents: list[str] = Field(default_factory=list, max_length=10)
    # Accepted for older clients; the link alone is enough now.
    resume: str | None = Field(None, max_length=100)
    initiative_bonus: int | None = Field(None, ge=-INITIATIVE_BONUS_LIMIT, le=INITIATIVE_BONUS_LIMIT)
    # Checked in merged_saves, like the sheet: "str" and "int" cannot be model fields.
    saves: dict[str, Any] | None = None
    role: Literal["player", "gm"] | None = None
    # "+ Ajouter un joueur": the seat joins this phone, which keeps its identity and its microphone.
    add_to_phone: bool = False


async def invitation_session(db, token: str, lock=False):
    invitation = await db.scalar(select(m.Invitation).where(m.Invitation.token_hash == digest(token)))
    if invitation is None:
        raise HTTPException(404, "Lien de table invalide")
    session = await (lock_session(db, invitation.session_id) if lock else db.get(m.Session, invitation.session_id))
    stored = (session.settings_json or {}).get("seat_link") or {}
    if (invitation.revoked_at or aware(invitation.expires_at) <= now()
            or stored.get("invitation_id") != invitation.id):
        raise HTTPException(410, "Lien de table expiré ou remplacé : demandez le nouveau QR code")
    if session.status in {"STOPPING", "ENDED"}:
        raise HTTPException(409, "Cette partie est terminée")
    return invitation, session


async def phone_people(db, session, actor) -> list[dict]:
    """Seats held by this phone: the holder (the browser identity) and its companions."""
    if actor is None:
        return []
    seats = table_seats(session.settings_json)
    holder = actor.person.id
    return [public_seat(seat) for seat in seats
            if seat.get("person_id") == holder or seat.get("phone_holder") == holder]


@router.post("/seat-invite/peek")
async def peek(data: TokenInput, request: Request, db: DB):
    request.app.state.limiter.check(f"seat-peek:{request.client.host if request.client else '?'}", 120, 300)
    _, session = await invitation_session(db, data.token)
    actor = await authenticate(request, db, optional=True)
    manager = False
    if actor is not None:
        try:
            manager = (await session_access(db, session.id, actor))[2]
        except HTTPException:
            manager = False
    seats = await seat_status(db, session)
    for seat in seats:
        seat.pop("phone_holder", None)
    return {"session_id": session.id, "title": session.title, "status": session.status, "seats": seats,
            "consents": {scope: CONSENT_TEXT[scope] for scope in required_scopes(session)},
            "phone": await phone_people(db, session, actor),
            "me": person_json(actor.person) if actor else None,
            "manager": manager, "open": not (session.settings_json or {}).get("seats_closed"),
            "signed_in_account": bool(actor and actor.user)}


def named_seat(seats: list[dict], player: str, character: str | None) -> dict | None:
    """The seat a typed name refers to. Two seats for one human would split their voice across two
    persons, so a known player or character name means that seat, never a duplicate."""
    def fold(value) -> str:
        return " ".join(str(value or "").split()).casefold()

    for key, wanted in (("player", fold(player)), ("character", fold(player)), ("character", fold(character))):
        seat = next((seat for seat in seats if wanted and fold(seat.get(key)) == wanted), None)
        if seat is not None:
            return seat
    return None


def apply_claim_fields(seats: list[dict], seat: dict, data: ClaimInput):
    if data.role == "gm" and any(other is not seat and other.get("role") == "gm" for other in seats):
        raise HTTPException(409, "Il y a déjà un MJ à cette table")
    if data.role is not None:
        seat["role"] = data.role
    if data.initiative_bonus is not None:
        seat["initiative_bonus"] = data.initiative_bonus
    saves = merged_saves(None, data.saves)
    if saves and not seat.get("person_id"):  # a persona taken back keeps its sheet; nothing filled stays null
        seat["saves"] = saves


async def claim_reply(db, session, seat, person, companion, resume=None) -> dict:
    voices = await live_voices(db, [person.id])
    return {"session_id": session.id, "seat": {**public_seat(seat), "voice_ready": person.id in voices},
            "person": person_json(person), "companion": companion, "resume": resume}


async def record_consents(db, session, person_id: str, granted: list[str]):
    for scope in required_scopes(session):
        if scope in granted and not await consent_active(db, person_id, scope):
            db.add(m.Consent(person_id=person_id, scope=scope, legal_text_hash=digest(CONSENT_TEXT[scope]),
                             version=1, method="table_seat"))


async def take_back(db, request, response, session, seat, person, actor, data) -> bool:
    """Connect this device to a held guest persona, on top of the devices already connected: each
    registers its own microphone for the same person. Returns True when it is a companion of the caller.

    An account keeps its own login: taking a persona without "add_to_phone" makes it speak as that
    persona, while "add_to_phone" keeps the caller's identity untouched. Its microphone stays registered
    to the account, so the consents given here are the account's.
    """
    if data.add_to_phone or (actor and actor.user):
        seat["phone_holder"] = actor.person.id
        seat.pop("holder_speaks_as", None)
        if not data.add_to_phone:
            seat["holder_speaks_as"] = True
            await record_consents(db, session, actor.person.id, data.consents)
        return True
    await create_auth(db, response, request.app.state.config, person)
    return False


@router.post("/seat-invite/claim")
async def claim(data: ClaimInput, request: Request, response: Response, db: DB):
    """Take a seat on this device.

    - device without a seat in this lobby: the seat's person becomes the device identity (cookie);
    - device already holding a seat: a free seat becomes a companion of the holder (same microphone,
      the holder's screen enrolls its voice and asks its questions with ?as_person=);
    - browser signed in with an account: the account itself takes a free seat (no logout);
    - seat held elsewhere: this device connects to that persona too, see take_back;
    - add_to_phone: whatever the seat, it becomes a companion and this device changes nothing else.
    """
    request.app.state.limiter.check(f"seat-claim:{request.client.host if request.client else '?'}", 40, 300)
    _, session = await invitation_session(db, data.token, lock=True)
    seats = table_seats(session.settings_json)
    if data.seat_id is None:
        name = " ".join((data.player or "").split())
        if not name:
            raise HTTPException(422, "Entrez votre nom")
        character = " ".join((data.character or "").split()) or None
        seat = named_seat(seats, name, character)
        if seat is None:
            if (session.settings_json or {}).get("seats_closed"):
                raise HTTPException(409, "La table est complète : demandez à l'organisateur")
            if len(seats) >= MAX_SEATS:
                raise HTTPException(409, "Table complète")
            seat = {"id": uuid4().hex[:12], "player": name, "character": character, "role": "player", "typed": True}
            seats.append(seat)
    else:
        seat = next((seat for seat in seats if seat["id"] == data.seat_id), None)
    if seat is None:
        raise HTTPException(404, "Place introuvable : le MJ a modifié la table, rechargez")
    apply_claim_fields(seats, seat, data)
    actor = await authenticate(request, db, optional=True)
    if data.add_to_phone:
        try:
            if actor is None:
                raise HTTPException(404)
            await session_access(db, session.id, actor)
        except HTTPException:
            raise HTTPException(409, "Rejoignez d'abord la table sur cet appareil") from None
    holder = None
    if actor is not None:
        holder = next((s for s in seats if s.get("person_id") == actor.person.id), None)
    if seat.get("person_id"):
        held = await db.get(m.Person, seat["person_id"])
        if held is None:
            raise HTTPException(410, "Joueur effacé : demandez à l'organisateur de libérer la place")
        if actor is not None and actor.person.id in {seat["person_id"], seat.get("phone_holder")}:
            companion = actor.person.id != seat["person_id"]  # reload during the onboarding, or another tab
            if companion and actor.user and not data.add_to_phone:
                seat["holder_speaks_as"] = True  # added to this phone earlier, now taken for good
                await record_consents(db, session, actor.person.id, data.consents)
        elif held.user_id:
            # The link hands over guest personas only: an account's person carries its rights in this
            # lobby, and its personal data. Its owner reaches it with their own link.
            raise HTTPException(409, "Ce personnage est lié à un compte : ouvrez le lien organisateur sur cet appareil")
        else:
            companion = await take_back(db, request, response, session, seat, held, actor, data)
        session.settings_json = {**session.settings_json, "table_seats": seats}
        await roster_changed(db, session.id)
        reply = await claim_reply(db, session, seat, held, companion)
        await db.commit()
        return reply
    missing = [scope for scope in required_scopes(session) if scope not in data.consents]
    if missing:
        raise HTTPException(422, "Consentements requis : " + ", ".join(missing))
    companion = data.add_to_phone or holder is not None
    if not companion and actor is not None and actor.user:
        person = actor.person
        participant = await db.scalar(select(m.SessionParticipant).where(
            m.SessionParticipant.session_id == session.id, m.SessionParticipant.person_id == person.id))
        if participant is None:
            participant = m.SessionParticipant(session_id=session.id, person_id=person.id, role="player")
            db.add(participant)
        participant.left_at, participant.is_player = None, True
        person.display_name = person.display_name or seat["player"]
    else:
        person = m.Person(display_name=seat["player"], is_ephemeral=True, owner_session_id=session.id)
        db.add(person)
        await db.flush()
        participant = m.SessionParticipant(session_id=session.id, person_id=person.id, role="guest", is_player=True)
        db.add(participant)
        if not companion:
            await create_auth(db, response, request.app.state.config, person)
    await db.flush()
    await record_consents(db, session, person.id, data.consents)
    resume = secret()
    seat.update(person_id=person.id, participant_id=participant.id, claimed_at=now().isoformat(),
                resume_hash=digest(resume))
    if companion:
        seat["phone_holder"] = actor.person.id
    else:
        seat.pop("phone_holder", None)
    await sync_character(db, session, seat)
    session.settings_json = {**session.settings_json, "table_seats": seats}
    session.version += 1
    await append_event(db, session.id, "participant.joined", {"participant_id": participant.id, "person_id": person.id},
                       f"seat-claim:{seat['id']}:{participant.id}")
    await roster_changed(db, session.id)
    reply = await claim_reply(db, session, seat, person, companion, resume)
    await db.commit()
    return reply


@router.get("/sessions/{session_id}/phone")
async def phone_state(session_id: UUID, db: DB, actor: Actor):
    """Phone lobby: the players of this phone (holder + companions) and the lobby status."""
    session, participant, _ = await session_access(db, str(session_id), actor)
    seats = await seat_status(db, session)
    mine = [seat for seat in seats if seat.get("person_id") == actor.person.id
            or seat.get("phone_holder") == actor.person.id]
    return {"session_id": session.id, "title": session.title, "status": session.status,
            "participant_id": participant.id if participant else None, "players": mine,
            "seats_total": len(seats), "seats_ready": sum(1 for seat in seats if seat["voice_enrolled"])}
