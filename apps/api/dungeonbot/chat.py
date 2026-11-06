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
from sqlalchemy import and_, or_, select

from . import models as m
from .domain import (
    INITIATIVE_BONUS_LIMIT,
    SAVE_LABELS,
    act_as,
    append_event,
    lock_session,
    roster_changed,
    save_text,
    seat_people,
    session_access,
)
from .roster import MAX_NPCS, PERSON_ROW, audience, npcs_of, roster_members, save_npcs, speaking_person
from .routes import DB, Actor
from .schemas import Input
from .security import Principal, aware
from .wake import WAKE_NAMES, WINDOW_DEFAULT, WINDOW_MAX, parse_wake

router = APIRouter(prefix="/api/v1")

MAX_DICE = 100
MAX_SIDES = 1000
MAX_MODIFIER = 1000
MAX_NPC_GROUP = 20
ALL_NPCS = {"all", "tout"}
SAVE_ABILITIES = {**{key: key for key in SAVE_LABELS}, "for": "str", "sag": "wis"}
MAX_SAVE_DC = 99
NOBODY = "Quelqu'un"  # a roll heard from an unattributed voice
NO_INITIATIVE = "Aucune initiative en cours : lancez /init"
HELP = f"""Commandes :
/init : lance l'initiative de toute la table
/roll 2d6+3 (ou /r) : lance des dés
/me sourit : décrit une action
/npc Gobelin +2 x4 : ajoute un PNJ, ou un groupe Gobelin 1 à 4 (MJ ou organisateur)
/npc -Gobelin : retire un PNJ ou tout son groupe ; /npc -all vide la liste ; /npc l'affiche
/next : passe au tour suivant (MJ ou organisateur)
/turn : à qui le tour ?
/rule question : pose une question de règles
/ask 5 qui a joué en dernier ? : question sur les dernières répliques ({WINDOW_DEFAULT} par défaut, {WINDOW_MAX} au plus)
/who : liste les personnes présentes
/help : affiche cette aide
@Nom message : message privé (plusieurs @ possibles)
{WAKE_NAMES[0].name}, ta question ? : question de règles, à l'écrit ou à voix haute
{WAKE_NAMES[0].name}, regarde les 5 derniers dialogues et dis-moi qui a joué : relit les répliques
{WAKE_NAMES[0].name}, lance 2d6+3 : lance des dés, à l'écrit ou à voix haute
{WAKE_NAMES[0].name}, à qui le tour ? ; {WAKE_NAMES[0].name}, tour suivant (MJ ou organisateur)
{WAKE_NAMES[0].name}, lance l'init : lance l'initiative (MJ ou organisateur)"""
LEAD_HELP = "/save dex 14 : jet de sauvegarde secret de tous les joueurs, DD facultatif (MJ ou organisateur)"


class ChatInput(Input):
    client_id: UUID
    body: str = Field(min_length=1, max_length=4000)


class CommandError(Exception):
    """Shown to the sender only."""


def visible_to(person_ids, secrets: bool = False):
    """`secrets`: this browser may read the group saves. They follow the reader, not the audience: a player
    holding the GM's seat on a shared phone reads for the GM, but not those."""
    shown = and_(m.ChatMessage.kind != "save", or_(
        m.ChatMessage.is_public.is_(True), m.ChatMessage.sender_person_id.in_(person_ids),
        m.ChatMessage.id.in_(select(m.ChatRecipient.message_id).where(m.ChatRecipient.person_id.in_(person_ids)))))
    return or_(shown, m.ChatMessage.kind == "save") if secrets else shown


def secret_reader(session, actor, manager: bool) -> bool:
    """A manager, or this browser's own person on a seat with role gm: a companion does not count."""
    seat = seat_people(session.settings_json).get(speaking_person(session, actor))
    return manager or bool(seat and seat.get("role") == "gm")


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


def table_lead(members: list[dict], person_id: str) -> bool:
    """The lobby manager, or the person on a seat with role gm. A seatless row's role comes from a sheet
    its owner edits, so it does not count."""
    row = next((member for member in members if member["person_id"] == person_id), None)
    return bool(row and (row["is_manager"] or (row["role"] == "gm" and not row["seat_id"].startswith(PERSON_ROW))))


def turns_of(session) -> dict | None:
    turns = (session.settings_json or {}).get("turns")
    return turns if isinstance(turns, dict) and turns.get("order") else None


def turn_line(turns: dict) -> str:
    return f"Tour {turns['round']} : {turns['order'][turns['index']]['name']}"


def npc_line(npc: dict) -> str:
    return f"{npc.get('name')} ({int(npc.get('initiative_bonus') or 0):+d})"


@dataclass
class Command:
    db: Any
    request: Any  # none for a spoken order
    session: Any
    actor: Any
    speaker_id: Any  # none for an unattributed voice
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

    async def players(self) -> set[str]:
        settings_seated = set(seat_people(self.session.settings_json))
        participants = (await self.db.scalars(select(m.SessionParticipant.person_id).where(
            m.SessionParticipant.session_id == self.session.id, m.SessionParticipant.left_at.is_(None),
            m.SessionParticipant.is_player.is_(True)))).all()
        # Table-link lobby: the seated people. Without seats: the players who joined.
        return settings_seated or set(participants)

    def lead(self) -> bool:
        return self.manager or table_lead(self.members, self.speaker_id)

    async def init(self, _):
        order = initiative_order(self.members, await self.players())
        if not order:
            raise CommandError("Personne n'est encore assis à la table")
        # The caller holds the session lock. A new initiative starts the turns over.
        turns = {"order": [{key: row[key] for key in ("name", "person_id") if key in row} for row in order],
                 "index": 0, "round": 1}
        self.session.settings_json = {**self.session.settings_json, "turns": turns}
        return await self.public("init", order_text(order), {"order": order})

    async def next_turn(self, _):
        if not self.lead():
            raise CommandError("Seul le MJ ou l'organisateur fait avancer les tours")
        turns = turns_of(self.session)
        if turns is None:
            raise CommandError(NO_INITIATIVE)
        index = turns["index"] + 1
        wrapped = index >= len(turns["order"])
        turns = {**turns, "index": 0 if wrapped else index, "round": turns["round"] + wrapped}
        self.session.settings_json = {**self.session.settings_json, "turns": turns}
        return await self.public("system", turn_line(turns))

    async def turn(self, _):
        turns = turns_of(self.session)
        if turns is None:
            raise CommandError(NO_INITIATIVE)
        return await self.private(turn_line(turns))

    async def heard_turn(self, _):
        """Asked aloud: the whole table heard the question, and the voice may be unattributed."""
        turns = turns_of(self.session)
        if turns is None:
            raise CommandError(NO_INITIATIVE)
        return await self.public("system", turn_line(turns))

    async def save(self, argument):
        if not secret_reader(self.session, self.actor, self.manager):
            raise CommandError("Seul le MJ ou l'organisateur lance un jet de sauvegarde secret")
        parsed = re.fullmatch(r"(\S+)(?:\s+(\d{1,3}))?", argument)
        ability = SAVE_ABILITIES.get(parsed.group(1).casefold()) if parsed else None
        if parsed is None or ability is None:
            raise CommandError("Usage : /save dex 14 (str dex con int wis cha, ou for sag ; DD facultatif)")
        dc = int(parsed.group(2)) if parsed.group(2) else None
        if dc is not None and not 1 <= dc <= MAX_SAVE_DC:
            raise CommandError(f"DD limité à {MAX_SAVE_DC}")
        players = await self.players()
        rows = []
        for member in self.members:
            if member["person_id"] not in players or member["role"] == "gm":
                continue
            stored = (member["saves"] or {}).get(ability)
            bonus, die = int(stored or 0), secrets.randbelow(20) + 1
            rows.append({"name": member["character"] or member["player"], "person_id": member["person_id"], "roll": die,
                         "bonus": bonus, "total": die + bonus, "passed": None if dc is None else die + bonus >= dc,
                         "missing_bonus": stored is None})
        if not rows:
            raise CommandError("Aucun joueur assis à la table")
        return await post_message(self.db, self.session.id, kind="save", body=save_text(ability, dc, rows), is_public=False,
                                  sender_person_id=self.speaker_id, sender_name=self.speaker_name,
                                  data={"ability": ability, "label": SAVE_LABELS[ability], "dc": dc, "rows": rows},
                                  client_id=self.client_id)

    async def lead_init(self, _):
        if not self.manager and not table_lead(self.members, self.speaker_id):
            raise CommandError("Seul le MJ ou l'organisateur peut lancer l'initiative ainsi")
        return await self.init("")

    async def roll(self, argument):
        result = roll_dice(argument)
        shown = f"{result['expression']} : {result['dice']}"
        if result["modifier"]:
            shown += f" {'+' if result['modifier'] > 0 else '-'} {abs(result['modifier'])}"
        return await self.public("roll", f"{shown} = {result['total']}", result)

    async def heard_roll(self, argument):
        """A roll asked in words: what was understood is shown, for the table to catch a bad transcription."""
        result = roll_dice(argument)
        return await self.public("roll", f"{result['expression']} → {result['total']}", result)

    async def me(self, argument):
        if not argument:
            raise CommandError("Décrivez l'action : /me sourit")
        return await self.public("me", argument)

    async def npc(self, argument):
        row = next((member for member in self.members if member["person_id"] == self.speaker_id), None)
        if not self.manager and (row is None or row["role"] != "gm"):
            raise CommandError("Seul le MJ ou l'organisateur gère les PNJ")
        npcs = npcs_of(self.session, self.speaker_id)
        if not argument:
            return await self.private("\n".join(npc_line(npc) for npc in npcs) or "Aucun PNJ sur votre fiche")
        if argument.startswith("-") and not argument[1:2].isdigit():
            return await self.remove_npcs(npcs, " ".join(argument[1:].split()))
        parsed = re.fullmatch(r"(.+?)(?:\s+([+-]\d{1,3}))?(?:\s+[x×](\d{1,3}))?", " ".join(argument.split()),
                              re.IGNORECASE)
        if not parsed or len(parsed.group(1)) > 100:
            raise CommandError("Usage : /npc Gobelin +2 x4, /npc -Gobelin, /npc -all ou /npc")
        name, bonus = parsed.group(1), int(parsed.group(2) or 0)
        if abs(bonus) > INITIATIVE_BONUS_LIMIT:
            raise CommandError(f"Bonus limité à ±{INITIATIVE_BONUS_LIMIT}")
        if parsed.group(3) is not None:
            return await self.add_npc_group(npcs, name, bonus, int(parsed.group(3)))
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

    async def add_npc_group(self, npcs, name, bonus, count):
        if not 1 <= count <= MAX_NPC_GROUP:
            raise CommandError(f"Groupe limité à {MAX_NPC_GROUP} PNJ")
        if len(npcs) + count > MAX_NPCS:
            raise CommandError(f"Fiche limitée à {MAX_NPCS} PNJ")
        numbered = re.compile(re.escape(name) + r"\s+(\d{1,6})", re.IGNORECASE)
        taken = [int(match.group(1)) for npc in npcs if (match := numbered.fullmatch(str(npc.get("name"))))]
        first = max(taken, default=0) + 1  # a second wave goes on from the first
        names = [f"{name} {first + index}" for index in range(count)]
        if len(names[-1]) > 100:
            raise CommandError("Nom de PNJ trop long")
        npcs += [{"id": secrets.token_hex(6), "name": added, "initiative_bonus": bonus} for added in names]
        save_npcs(self.session, self.speaker_id, npcs)
        await roster_changed(self.db, self.session.id)
        shown = names[0] if count == 1 else f"{names[0]} à {names[-1]}"
        return await self.private(f"PNJ enregistrés : {shown} ({bonus:+d})")

    async def remove_npcs(self, npcs, name):
        if name.casefold() in ALL_NPCS:
            if not npcs:
                raise CommandError("Aucun PNJ sur votre fiche")
            kept, shown = [], f"Liste de PNJ vidée ({len(npcs)})"
        else:
            # The name, and its numbered group: "-Gobelin" also takes Gobelin 1 to Gobelin 4.
            group = re.compile(re.escape(name) + r"(?:\s+\d+)?", re.IGNORECASE)
            kept = [npc for npc in npcs if not group.fullmatch(str(npc.get("name")))]
            gone = len(npcs) - len(kept)
            if not gone:
                raise CommandError(f"Aucun PNJ nommé {name} sur votre fiche")
            shown = f"PNJ retiré : {name}" if gone == 1 else f"PNJ retirés : {name} ({gone})"
        save_npcs(self.session, self.speaker_id, kept)
        await roster_changed(self.db, self.session.id)
        return await self.private(shown)

    async def rule(self, argument):
        if not argument:
            raise CommandError("Posez la question : /rule portée d'une boule de feu")
        return await self.submit(argument)

    async def ask(self, argument):
        parsed = re.fullmatch(r"(?:(\d{1,3})\s+)?(.+)", argument, re.DOTALL)
        if not parsed:
            raise CommandError("Posez la question : /ask 5 qui a joué en dernier ?")
        lines = int(parsed.group(1)) if parsed.group(1) else WINDOW_DEFAULT
        return await self.submit(parsed.group(2), window=max(1, min(lines, WINDOW_MAX)))

    async def submit(self, text, window=None):
        from .knowledge import Question, submit_question

        person = await self.db.get(m.Person, self.speaker_id)
        asker = self.actor if person.id == self.actor.person.id else Principal(self.actor.auth, person, None)
        result = await submit_question(UUID(self.session.id), Question(question=text[:2000]), self.request, self.db,
                                       asker, client_id=self.client_id, window=window)
        if result["message"] is None:
            raise CommandError("Aucun agent n'a pris cette question en charge")
        return result["message"]

    async def who(self, _):
        lines = [f"{'●' if member['online'] else '○'} {member['player']}"
                 + (f" ({member['character']})" if member["character"] else "")
                 + (" · MJ" if member["role"] == "gm" else "") for member in self.members]
        return await self.private("\n".join(lines) or "Personne à la table")

    async def help(self, _):
        lead = secret_reader(self.session, self.actor, self.manager)
        return await self.private(f"{HELP}\n{LEAD_HELP}" if lead else HELP)


# The owner keeps the typed /init open to everyone. To close it, map "/init" to Command.lead_init.
COMMANDS = {"/init": Command.init, "/roll": Command.roll, "/r": Command.roll, "/me": Command.me, "/npc": Command.npc,
            "/rule": Command.rule, "/ask": Command.ask, "/who": Command.who, "/help": Command.help,
            "/next": Command.next_turn, "/turn": Command.turn, "/save": Command.save,
            # French names: silent aliases, kept out of the help and of the hints.
            "/pnj": Command.npc, "/regle": Command.rule, "/règle": Command.rule, "/r?": Command.rule,
            "/qui": Command.who, "/aide": Command.help}
WRITTEN_ORDERS = {"init": Command.lead_init, "roll": Command.heard_roll, "next": Command.next_turn,
                  "turn": Command.turn, "rule": Command.rule, "ask": Command.ask}
SPOKEN_ORDERS = {**WRITTEN_ORDERS, "turn": Command.heard_turn}


async def run_command(command: Command, text: str):
    word, _, argument = text.partition(" ") if " " in text else (text.split("\n")[0], "", text.partition("\n")[2])
    handler = COMMANDS.get(word.lower())
    if handler is None:
        return await command.private(f"Commande inconnue : {word}. Tapez /help.")
    return await run_handler(command, handler, argument.strip())


async def run_handler(command: Command, handler, argument: str):
    session_id = command.session.id  # the rollback below expires the ORM objects
    try:
        return await handler(command, argument)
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
    session, _, manager = await session_access(db, str(session_id), actor)
    condition = [m.ChatMessage.session_id == session.id,
                 visible_to(audience(session, actor), secret_reader(session, actor, manager))]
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
    command = Command(db, request, session, actor, speaker_id, speaker_name, manager, members, client_id)
    if text.startswith("/"):
        return await run_command(command, text)
    call = parse_wake(text)
    if call and call.kind in WRITTEN_ORDERS:
        argument = f"{call.count} {call.text}" if call.kind == "ask" else call.text
        return await run_handler(command, WRITTEN_ORDERS[call.kind], argument)
    targets, rest = parse_mentions(text, members)
    if not rest:
        raise HTTPException(422, "Écrivez un message")
    if targets:
        return await post_message(db, session.id, kind="whisper", body=rest, is_public=False, client_id=client_id,
                                  sender_person_id=speaker_id, sender_name=speaker_name,
                                  recipients=tuple((row["person_id"], row["player"]) for row in targets))
    return await post_message(db, session.id, kind="say", body=rest, sender_person_id=speaker_id,
                              sender_name=speaker_name, client_id=client_id)


async def run_spoken(db, app, session, speaker_id: str | None, manager: bool, client_id: str, kind: str, argument=""):
    """An order heard aloud. Runs inside the worker's transaction for a transcript: it must neither commit
    nor roll back, so it stops at the CommandError run_handler would treat the same way. A roll beyond the
    bounds does nothing, and an unattributed voice has nobody to tell."""
    members = await roster_members(db, app, session)
    name = await person_name(db, session, speaker_id) if speaker_id else None
    command = Command(db, None, session, None, speaker_id, name or NOBODY, manager, members, client_id)
    try:
        return await SPOKEN_ORDERS[kind](command, argument)
    except CommandError as error:
        return await command.private(str(error)) if speaker_id and kind != "roll" else None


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
        existing = await send_line(db, request, session, actor, speaker_id, manager, data.body, client_id)
    messages = await messages_json(db, [existing])
    await db.commit()
    return {"messages": messages}
