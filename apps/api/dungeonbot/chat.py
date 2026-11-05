"""Lobby chat: table talk, whispers to several people, dice, initiative and rule questions.

Bodies never enter the ledger, which every participant reads: a message only emits `chat.message` with
its id, and each client refetches what it may see. Like direct messages, the chat stays out of the
chronicle exports and of the assistant context.
"""
import re
import secrets
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import Field
from sqlalchemy import or_, select

from . import models as m
from .domain import (
    INITIATIVE_BONUS_LIMIT,
    act_as,
    append_event,
    lock_session,
    roster_changed,
    seat_people,
    session_access,
)
from .roster import MAX_NPCS, audience, npcs_of, roster_members, save_npcs, speaking_person
from .routes import DB, Actor
from .schemas import Input
from .security import Principal, aware

router = APIRouter(prefix="/api/v1")

MAX_DICE = 100
MAX_SIDES = 1000
MAX_MODIFIER = 1000
HELP = """Commandes :
/init : lance l'initiative de toute la table
/roll 2d6+3 (ou /r) : lance des dés
/me sourit : décrit une action
/pnj Gobelin +2, /pnj -Gobelin : ajoute ou retire un PNJ (MJ ou organisateur)
/regle question (ou /r?) : pose une question de règles
/qui : liste les personnes présentes
@Nom message : message privé (plusieurs @ possibles)"""


class ChatInput(Input):
    client_id: UUID
    body: str = Field(min_length=1, max_length=4000)


class CommandError(Exception):
    """Shown to the sender only."""


def visible_to(person_ids):
    return or_(m.ChatMessage.is_public.is_(True), m.ChatMessage.sender_person_id.in_(person_ids),
               m.ChatMessage.id.in_(select(m.ChatRecipient.message_id).where(m.ChatRecipient.person_id.in_(person_ids))))


async def messages_json(db, rows) -> list[dict]:
    ids = [row.id for row in rows]
    recipients: dict[str, list[dict]] = {}
    if ids:
        for row in (await db.scalars(select(m.ChatRecipient).where(m.ChatRecipient.message_id.in_(ids)))).all():
            recipients.setdefault(row.message_id, []).append({"person_id": row.person_id, "name": row.name})
    return [{
        "id": row.id, "created_at": aware(row.created_at).isoformat(), "kind": row.kind,
        # A system line is the table talking: its sender column only ties it to the person for erasure.
        "sender_person_id": None if row.kind == "system" else row.sender_person_id,
        "sender_name": None if row.kind == "system" else row.sender_name,
        "recipients": sorted(recipients.get(row.id, []), key=lambda item: item["name"]),
        "body": row.body, "data": row.data_json or {},
    } for row in rows]


async def post_message(db, session_id: str, *, kind: str, body: str, sender_person_id: str | None = None,
                       sender_name: str | None = None, about_person_id: str | None = None, is_public: bool = True,
                       recipients: tuple[tuple[str, str], ...] = (), data: dict[str, Any] | None = None,
                       client_id: str | None = None) -> m.ChatMessage:
    identifier = m.uid()
    event = await append_event(db, session_id, "chat.message", {"message_id": identifier}, f"chat:{identifier}")
    row = m.ChatMessage(id=identifier, session_id=session_id, seq=event.seq, kind=kind, is_public=is_public, body=body,
                        sender_person_id=sender_person_id, sender_name=sender_name, about_person_id=about_person_id,
                        client_id=client_id, data_json=data or {})
    db.add(row)
    await db.flush()
    for person_id, name in recipients:
        db.add(m.ChatRecipient(message_id=identifier, person_id=person_id, name=name[:100]))
    await db.flush()
    return row


async def person_name(db, session, person_id: str) -> str | None:
    seat = seat_people(session.settings_json).get(person_id)
    if seat:
        return str(seat.get("player") or "?")
    person = await db.get(m.Person, person_id)
    return person.display_name if person else None


def parse_mentions(text: str, members: list[dict]) -> tuple[list[dict], str]:
    """Leading @Name mentions, longest name first; returns the people named and the text after them."""
    names = sorted({(name, member["seat_id"]) for member in members for name in (member["player"], member["character"])
                    if name}, key=lambda item: -len(item[0]))
    by_seat = {member["seat_id"]: member for member in members}
    found: dict[str, dict] = {}
    rest = text
    while rest.startswith("@"):
        tail = rest[1:]
        matches = [(match.end(), seat_id) for name, seat_id in names
                   if (match := re.match(r"\s+".join(map(re.escape, name.split())) + r"(?!\w)", tail, re.IGNORECASE))]
        if not matches:
            raise HTTPException(422, f"Personne à ce nom ici : @{tail.split(maxsplit=1)[0] if tail.split() else ''}")
        end = max(match[0] for match in matches)
        targets = {seat_id for length, seat_id in matches if length == end}
        if len(targets) > 1:
            raise HTTPException(422, f"Plusieurs personnes portent ce nom : @{tail[:end]}")
        member = by_seat[targets.pop()]
        if not member["person_id"]:
            raise HTTPException(422, f"{member['player']} n'a pas encore rejoint la table")
        found[member["person_id"]] = member
        rest = tail[end:].lstrip(" \t\r\n,:;")
    return list(found.values()), rest.strip()


def roll_dice(expression: str) -> dict[str, Any]:
    text = re.sub(r"\s*([+-])\s*", r"\1", expression.strip().lower()) or "d20"
    if len(text) > 40:
        raise CommandError("Formule de dés trop longue")
    dice: list[int] = []
    modifier = total = position = 0
    while position < len(text):
        term = re.compile(r"([+-]?)(?:(\d*)d(\d+)|(\d+))").match(text, position)
        if not term or (position and not term.group(1)):
            raise CommandError("Formule de dés invalide : essayez /roll 2d6+3")
        sign = -1 if term.group(1) == "-" else 1
        if term.group(4) is not None:
            modifier += sign * int(term.group(4))
        else:
            count, sides = int(term.group(2) or 1), int(term.group(3))
            if not 1 <= count <= MAX_DICE - len(dice) or not 2 <= sides <= MAX_SIDES:
                raise CommandError(f"Dés limités à {MAX_DICE} dés de {MAX_SIDES} faces")
            rolled = [secrets.randbelow(sides) + 1 for _ in range(count)]
            dice += rolled
            total += sign * sum(rolled)
        position = term.end()
    if not dice or abs(modifier) > MAX_MODIFIER:
        raise CommandError("Formule de dés invalide : essayez /roll 2d6+3")
    return {"expression": text, "dice": dice, "modifier": modifier, "total": total + modifier}


def initiative_order(members: list[dict], players: set[str]) -> list[dict[str, Any]]:
    rows = []

    def roll(name, bonus, **extra):
        die = secrets.randbelow(20) + 1
        rows.append({"name": name, "roll": die, "bonus": bonus, "total": die + bonus, **extra})

    for member in members:
        if member["person_id"] in players:
            roll(member["character"] or member["player"], member["initiative_bonus"], npc=False,
                 person_id=member["person_id"])
        for npc in member["npcs"]:
            roll(npc["name"], npc["initiative_bonus"], npc=True)
    rows.sort(key=lambda row: (-row["total"], -row["bonus"], row["npc"], row["name"].casefold()))
    return rows


def order_text(order: list[dict]) -> str:
    return "Initiative : " + ", ".join(f"{row['name']} {row['total']}" for row in order)


@dataclass
class Command:
    db: Any
    request: Request
    session: Any
    actor: Principal
    speaker_id: str
    speaker_name: str
    manager: bool
    members: list[dict]
    client_id: str

    async def public(self, kind, body, data=None):
        return await post_message(self.db, self.session.id, kind=kind, body=body, sender_person_id=self.speaker_id,
                                  sender_name=self.speaker_name, data=data, client_id=self.client_id)

    async def private(self, body):
        return await post_message(self.db, self.session.id, kind="system", body=body, is_public=False,
                                  sender_person_id=self.speaker_id, sender_name=self.speaker_name,
                                  recipients=((self.speaker_id, self.speaker_name),), client_id=self.client_id)

    async def init(self, _):
        settings_seated = set(seat_people(self.session.settings_json))
        participants = (await self.db.scalars(select(m.SessionParticipant.person_id).where(
            m.SessionParticipant.session_id == self.session.id, m.SessionParticipant.left_at.is_(None),
            m.SessionParticipant.is_player.is_(True)))).all()
        # Table-link lobby: the seated people. Without seats: the players who joined.
        order = initiative_order(self.members, settings_seated or set(participants))
        if not order:
            raise CommandError("Personne n'est encore assis à la table")
        return await self.public("init", order_text(order), {"order": order})

    async def roll(self, argument):
        result = roll_dice(argument)
        shown = f"{result['expression']} : {result['dice']}"
        if result["modifier"]:
            shown += f" {'+' if result['modifier'] > 0 else '-'} {abs(result['modifier'])}"
        return await self.public("roll", f"{shown} = {result['total']}", result)

    async def me(self, argument):
        if not argument:
            raise CommandError("Décrivez l'action : /me sourit")
        return await self.public("me", argument)

    async def npc(self, argument):
        row = next((member for member in self.members if member["person_id"] == self.speaker_id), None)
        if not self.manager and (row is None or row["role"] != "gm"):
            raise CommandError("Seul le MJ ou l'organisateur gère les PNJ")
        npcs = npcs_of(self.session, self.speaker_id)
        if argument.startswith("-") and not argument[1:2].isdigit():
            name = " ".join(argument[1:].split())
            kept = [npc for npc in npcs if str(npc.get("name")).casefold() != name.casefold()]
            if len(kept) == len(npcs):
                raise CommandError(f"Aucun PNJ nommé {name} sur votre fiche")
            save_npcs(self.session, self.speaker_id, kept)
            await roster_changed(self.db, self.session.id)
            return await self.private(f"PNJ retiré : {name}")
        parsed = re.fullmatch(r"(.+?)(?:\s+([+-]\d{1,3}))?", " ".join(argument.split()))
        if not parsed or len(parsed.group(1)) > 100:
            raise CommandError("Usage : /pnj Gobelin +2 ou /pnj -Gobelin")
        name, bonus = parsed.group(1), int(parsed.group(2) or 0)
        if abs(bonus) > INITIATIVE_BONUS_LIMIT:
            raise CommandError(f"Bonus limité à ±{INITIATIVE_BONUS_LIMIT}")
        known = next((npc for npc in npcs if str(npc.get("name")).casefold() == name.casefold()), None)
        if known is not None:
            known["initiative_bonus"] = bonus
        elif len(npcs) >= MAX_NPCS:
            raise CommandError(f"Fiche limitée à {MAX_NPCS} PNJ")
        else:
            npcs.append({"id": secrets.token_hex(6), "name": name, "initiative_bonus": bonus})
        save_npcs(self.session, self.speaker_id, npcs)
        await roster_changed(self.db, self.session.id)
        # Sender only: NPC names reach the table through /init, not before.
        return await self.private(f"PNJ enregistré : {name} ({bonus:+d})")

    async def rule(self, argument):
        if not argument:
            raise CommandError("Posez la question : /regle portée d'une boule de feu")
        from .knowledge import Question, submit_question

        person = await self.db.get(m.Person, self.speaker_id)
        asker = self.actor if person.id == self.actor.person.id else Principal(self.actor.auth, person, None)
        result = await submit_question(UUID(self.session.id), Question(question=argument[:2000]), self.request, self.db,
                                       asker, client_id=self.client_id)
        if result["message"] is None:
            raise CommandError("Aucun agent n'a pris cette question en charge")
        return result["message"]

    async def who(self, _):
        lines = [f"{'●' if member['online'] else '○'} {member['player']}"
                 + (f" ({member['character']})" if member["character"] else "")
                 + (" · MJ" if member["role"] == "gm" else "") for member in self.members]
        return await self.private("\n".join(lines) or "Personne à la table")

    async def help(self, _):
        return await self.private(HELP)


COMMANDS = {"/init": Command.init, "/roll": Command.roll, "/r": Command.roll, "/me": Command.me, "/pnj": Command.npc,
            "/regle": Command.rule, "/règle": Command.rule, "/r?": Command.rule, "/qui": Command.who,
            "/aide": Command.help}


async def run_command(command: Command, text: str):
    word, _, argument = text.partition(" ") if " " in text else (text.split("\n")[0], "", text.partition("\n")[2])
    handler = COMMANDS.get(word.lower())
    session_id = command.session.id  # the rollback below expires the ORM objects
    if handler is None:
        return await command.private(f"Commande inconnue : {word}. Tapez /aide.")
    try:
        return await handler(command, argument.strip())
    except CommandError as error:
        return await command.private(str(error))
    except HTTPException as error:
        # Rule question refused (plugin off, no game base, agents busy): the writes before it are void.
        await command.db.rollback()
        command.session = await lock_session(command.db, session_id)
        return await command.private(str(error.detail))


@router.get("/sessions/{session_id}/chat")
async def read_chat(session_id: UUID, db: DB, actor: Actor, after: int | None = Query(None, ge=0),
                    limit: int = Query(200, ge=1, le=500)):
    session, _, _ = await session_access(db, str(session_id), actor)
    condition = [m.ChatMessage.session_id == session.id, visible_to(audience(session, actor))]
    if after is None:
        rows = list((await db.scalars(select(m.ChatMessage).where(*condition)
                                      .order_by(m.ChatMessage.seq.desc()).limit(limit))).all())[::-1]
    else:
        rows = list((await db.scalars(select(m.ChatMessage).where(*condition, m.ChatMessage.seq > after)
                                      .order_by(m.ChatMessage.seq).limit(limit))).all())
    return {"messages": await messages_json(db, rows), "cursor": str(rows[-1].seq if rows else after or 0)}


async def send_line(db, request, session, actor, speaker_id, manager, body, client_id):
    """Parse one line and store its message. The caller holds the session lock."""
    members = await roster_members(db, request.app, session)
    speaker_name = await person_name(db, session, speaker_id) or "?"
    text = body.strip()
    if text.startswith("/"):
        return await run_command(Command(db, request, session, actor, speaker_id, speaker_name, manager, members,
                                         client_id), text)
    targets, rest = parse_mentions(text, members)
    if not rest:
        raise HTTPException(422, "Écrivez un message")
    if targets:
        return await post_message(db, session.id, kind="whisper", body=rest, is_public=False, client_id=client_id,
                                  sender_person_id=speaker_id, sender_name=speaker_name,
                                  recipients=tuple((row["person_id"], row["player"]) for row in targets))
    return await post_message(db, session.id, kind="say", body=rest, sender_person_id=speaker_id,
                              sender_name=speaker_name, client_id=client_id)


@router.post("/sessions/{session_id}/chat")
async def write_chat(session_id: UUID, data: ChatInput, request: Request, db: DB, actor: Actor,
                     as_person: UUID | None = None):
    _, _, manager = await session_access(db, str(session_id), actor)
    request.app.state.limiter.check(f"chat:{actor.person.id}", 60, 60)
    session = await lock_session(db, str(session_id))
    speaker_id = (await act_as(db, actor, session.id, as_person)).person.id if as_person else speaking_person(session, actor)
    client_id = str(data.client_id)
    existing = await db.scalar(select(m.ChatMessage).where(m.ChatMessage.session_id == session.id,
        m.ChatMessage.sender_person_id == speaker_id, m.ChatMessage.client_id == client_id))
    if existing is None:
        if session.status in {"STOPPING", "ENDED"}:
            raise HTTPException(409, "Cette partie est terminée")
        existing = await send_line(db, request, session, actor, speaker_id, manager, data.body, client_id)
    messages = await messages_json(db, [existing])
    await db.commit()
    return {"messages": messages}
