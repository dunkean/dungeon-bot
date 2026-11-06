"""Wake names: how a written or spoken line addresses the table assistant. Pure text, no I/O.

The name also occurs in play ("Merlin est mort"), so a line fires only when it both opens with the bare
name and reads as an address. The rule, in order; when in doubt it does not fire:

1. The line opens with a name, after at most two lead words ("hé", "ok", "dis"). An article ("l'oracle",
   "le grimoire") or a name further in the sentence is table talk.
2. Nothing after the name: the name alone. The next line of the same speaker may carry the request.
3. What follows is an initiative order: fires, with or without a pause after the name.
4. It opens with an unambiguous interrogative ("comment", "combien", "pourquoi", "quel", "est-ce que",
   "qu'est-ce", "c'est quoi"): fires, with or without a pause. Whisper does not always write the comma.
5. Only after a pause written after the name (",", ":", "?", "…"), it also fires when it ends with "?", or
   opens with a weaker question form ("qui", "que", "quand", "peut-on", "explique", "rappelle-moi").
   Without that pause "Merlin est mort ?" and "Merlin qui dort" are about Merlin, so they do not fire.
6. It orders a rule ("donne-moi la règle du camouflage"): fires, with or without a pause.
7. Anything else, a plain statement after a comma included, is table talk.

Rule 3 also covers the other orders, each a whole sentence: a dice roll ("lance deux d6 plus trois") and the
turn orders ("tour suivant", "à qui le tour"). "lance" and "jette" with anything but dice stay silent, even
with a question mark: an order that was not understood must not become a rule question.

"regarde" opens a question about the recent transcript, the only request that carries table talk. It needs
the window ("regarde les 5 derniers dialogues et ...") or, after a pause, a question ("regarde qui a joué").
"Merlin regarde la porte" and "Merlin, regarde la porte." do not fire.

The line after a lone name follows rules 3 to 5, the name alone counting as the pause.
"""
import re
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class WakeName:
    name: str
    spellings: tuple[str, ...]  # compared without case, accents, hyphens or spaces


# Active names: one line each, and several can be active at once.
WAKE_NAMES: tuple[WakeName, ...] = (
    WakeName("Merlin", ("merlin", "merlain", "merlaine")),
)

LEAD_WORDS = frozenset({"he", "hey", "eh", "ok", "okay", "dis"})
MAX_LEAD_WORDS = 2
MAX_NAME_WORDS = 3

WAKE_WINDOW_MS = 8000  # a lone name waits this long for the rest of the sentence
WAKE_OVERLAP_MS = 1000  # segmentation may overlap the two halves slightly
WAKE_COOLDOWN_MS = 5000  # two microphones on one person give near-duplicates
WAKE_MAX_AGE_MS = 60000  # a final delivered later than this is a replay, not a request
WAKE_MEMORY = 512

WINDOW_DEFAULT = 10  # transcript lines read by "regarde" and /ask
WINDOW_MAX = 50

NUMBER_WORDS = {
    "un": 1, "une": 1, "deux": 2, "trois": 3, "quatre": 4, "cinq": 5, "six": 6, "sept": 7, "huit": 8, "neuf": 9,
    "dix": 10, "onze": 11, "douze": 12, "treize": 13, "quatorze": 14, "quinze": 15, "seize": 16, "dix-sept": 17,
    "dix-huit": 18, "dix-neuf": 19, "vingt": 20, "trente": 30, "quarante": 40, "cinquante": 50, "soixante": 60,
    "cent": 100,
}

# Only a whole sentence that is this order: a question that merely mentions initiative goes to the agent.
VOICE_INITIATIVE = re.compile(
    r"(?:(?:on\s+)?(?:lance[zr]?|fais|faites|faire|jette[zr]?)\s+"
    r"(?:l['’\s]\s*|les?\s+|un\s+jet\s+d['’\s]\s*)?)?init(?:iatives?)?",
    re.IGNORECASE)

_WORD = re.compile(r"[^\W_]+")
_OPENING = re.compile(r"[\s\"'«“‘(\[—–…-]*")  # "@Merlin" and "/merlin" stay out
_INSIDE_NAME = re.compile(r"[\s-]+")
_AFTER_LEAD = re.compile(r"[\s,.!…-]+")
_PAUSE = re.compile(r"\s*(?:[,:;.!?…—–]|-\s)")
_UNAMBIGUOUS = re.compile(
    r"(?:comment|combien|pourquoi|quel(?:le)?s?|lequel|laquelle|lesquel(?:le)?s"
    r"|est-ce\s+qu(?:e\b|')|qu'est-ce\b|c'est\s+quoi)\b")
_WEAK = re.compile(
    r"(?:qui|que|quoi|qu'|où|quand|[aà]\s+(?:quel|qui|quoi|combien)|de\s+quoi|explique|rappelle|d[ée]cris"
    r"|r[ée]sume|[^\W\d_]+-(?:t-)?(?:je|tu|il|elle|on|nous|vous|ils|elles|moi)\b)(?:\b|(?<='))")
_RULE_ORDER = re.compile(r"(?:donne|dis|explique|rappelle|lis|montre)(?:[\s-]+(?:moi|nous))?\s+.*\br[eè]gles?\b")
_NUMBER = r"(?:\d+|" + "|".join(sorted(NUMBER_WORDS, key=len, reverse=True)) + ")"
_WRITTEN_DICE = re.compile(r"(?:[+-]?(?:\d*d\d+|\d+))+")
_SPOKEN_DICE = re.compile(
    rf"(?:(?P<count>{_NUMBER})\s*)?(?:d|de|des)(?:\s+(?:de|a))?\s*(?P<sides>{_NUMBER})(?:\s+faces)?"
    rf"(?:\s*(?P<sign>plus|moins|\+|-)\s*(?P<bonus>{_NUMBER}))?")
_ROLL_ORDER = re.compile(r"(?:on\s+)?(?P<verb>lance[zr]?|jette[z]?|jeter)\s+(?P<what>.+)")
_NEXT_TURN = re.compile(r"(?:(?:au|joueur|tour)\s+)?suivant|prochain\s+tour|tour\s+d'apres")
_WHOSE_TURN = re.compile(r"(?:c'est\s+)?a\s+qui\s+(?:le\s+tour|de\s+jouer|le\s+tour\s+de\s+jouer)|c'est\s+a\s+qui"
                         r"|c'est\s+(?:le\s+|au\s+)?tour\s+de\s+qui|qui\s+joue")
_WINDOW = re.compile(
    rf"regarde\s+(?:(?:les?|la)\s+)?(?:(?P<before>{_NUMBER})\s+)?derni[eè]re?(?P<plural>s?)\s+"
    rf"(?:(?P<after>{_NUMBER})\s+)?(?:dialogues?|r[eé]pliques?|[eé]changes?|phrases?)\b[\s,:;]*(?:(?:et|puis)\s+)?",
    re.IGNORECASE)
_LOOK = re.compile(r"regarde(?=[\s,:;]|$)[\s,:;]*(?:(?:et|puis)\s+)?", re.IGNORECASE)


def fold(text: str) -> str:
    """Lowercase, without accents."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def compact(text: str) -> str:
    return re.sub(r"[\s-]+", "", fold(text))


@dataclass(frozen=True)
class WakeCall:
    kind: Literal["name", "init", "rule", "roll", "next", "turn", "ask"]
    text: str = ""
    count: int = 0  # "ask": how many transcript lines to read


def is_initiative(text: str) -> bool:
    return bool(VOICE_INITIATIVE.fullmatch(text.strip(" .,!?…")))


def find_name(text: str) -> int | None:
    """Where the opening wake name ends, or None when the line does not open with one."""
    words = list(_WORD.finditer(text))
    if not words or not _OPENING.fullmatch(text[:words[0].start()]):
        return None
    spellings = {compact(spelling) for name in WAKE_NAMES for spelling in name.spellings}
    for lead in range(min(MAX_LEAD_WORDS, len(words) - 1) + 1):
        if lead and (fold(words[lead - 1].group()) not in LEAD_WORDS
                     or not _AFTER_LEAD.fullmatch(text[words[lead - 1].end():words[lead].start()])):
            return None
        for count in range(min(MAX_NAME_WORDS, len(words) - lead), 0, -1):
            parts = words[lead:lead + count]
            joined = all(_INSIDE_NAME.fullmatch(text[left.end():right.start()])
                         for left, right in zip(parts, parts[1:], strict=False))
            if joined and compact("".join(part.group() for part in parts)) in spellings:
                return parts[-1].end()
    return None


def _asks(rest: str, paused: bool) -> bool:
    opening = rest.casefold().replace("’", "'")
    if _UNAMBIGUOUS.match(opening) or _RULE_ORDER.match(opening):
        return True
    return paused and (rest.rstrip().endswith("?") or bool(_WEAK.match(opening)))


def number(text: str) -> int:
    return int(text) if text.isdigit() else NUMBER_WORDS[text]


def spoken_dice(text: str) -> str | None:
    """The /roll expression of a written or transcribed formula: "deux dés de 6 plus trois" -> "2d6+3"."""
    folded = fold(text).replace("−", "-").strip(" .,!?…")
    written = re.sub(r"\s+", "", folded)
    if "d" in written and _WRITTEN_DICE.fullmatch(written):
        return written
    match = _SPOKEN_DICE.fullmatch(folded)
    if not match:
        return None
    formula = f"{number(match['count']) if match['count'] else 1}d{number(match['sides'])}"
    if match["bonus"]:
        formula += ("+" if match["sign"] in {"plus", "+"} else "-") + str(number(match["bonus"]))
    return formula


def _roll_order(rest: str) -> tuple[str | None, bool]:
    """The formula of a roll order, and whether the line is an order whose dice were not understood."""
    match = _ROLL_ORDER.fullmatch(fold(rest).strip(" .,!?…"))
    if not match or is_initiative(rest):
        return None, False
    formula = spoken_dice(match["what"])
    return formula, formula is None and match["verb"] not in {"lancer", "jeter"}


def _read_ask(rest: str, paused: bool) -> WakeCall | None:
    window = _WINDOW.match(rest)
    if window:
        count = window["before"] or window["after"]
        lines = number(count.casefold()) if count else WINDOW_DEFAULT if window["plural"] else 1
        question = rest[window.end():].strip()
        return WakeCall("ask", question, max(1, min(lines, WINDOW_MAX))) if question else None
    question = rest[_LOOK.match(rest).end():].strip()  # type: ignore[union-attr]
    return WakeCall("ask", question, WINDOW_DEFAULT) if question and paused and _asks(question, True) else None


def read_request(rest: str, paused: bool) -> WakeCall | None:
    if is_initiative(rest):
        return WakeCall("init", rest)
    order = fold(rest).replace("’", "'").strip(" .,!?…")
    if _NEXT_TURN.fullmatch(order):
        return WakeCall("next")
    if _WHOSE_TURN.fullmatch(order):
        return WakeCall("turn")
    formula, not_understood = _roll_order(rest)
    if formula:
        return WakeCall("roll", formula)
    if not_understood:
        return None
    if _LOOK.match(rest):
        return _read_ask(rest, paused)
    return WakeCall("rule", rest) if _asks(rest, paused) else None


def parse_wake(text: str) -> WakeCall | None:
    """The request of a line that addresses the assistant; None for table talk."""
    end = find_name(text)
    if end is None:
        return None
    after = text[end:]
    rest = after.lstrip(" \t\r\n,:;.!?…—–-").strip()
    if not _WORD.search(rest):
        return WakeCall("name")
    return read_request(rest, bool(_PAUSE.match(after)))


def unparsed_roll(text: str) -> bool:
    """A roll order whose dice were not understood, with or without the name: it does nothing."""
    end = find_name(text)
    rest = text if end is None else text[end:].lstrip(" \t\r\n,:;.!?…—–-")
    return _roll_order(rest)[1]


def failed_order(text: str) -> bool:
    """Addressed by name, but its dice were not understood: it belongs to nobody, automatic answers included."""
    return find_name(text) is not None and unparsed_roll(text)


def parse_follow_up(text: str) -> WakeCall | None:
    """The line right after a lone name: the name was the pause."""
    return read_request(text.strip(), True)


class WakeListener:
    """Timestamps only, never any text, on the session timeline of the utterances: delivery delays do not
    matter. Bounded by WAKE_MEMORY entries. Lives in app.state, the API being a single process."""

    def __init__(self) -> None:
        self.waiting: OrderedDict[tuple[str, str], float] = OrderedDict()
        self.fired: OrderedDict[tuple[str, str | None], float] = OrderedDict()

    @staticmethod
    def _keep(table: OrderedDict, key: tuple, value: float) -> None:
        table[key] = value
        table.move_to_end(key)
        while len(table) > WAKE_MEMORY:
            table.popitem(last=False)

    def wait_for(self, session_id: str, speaker: str, end_ms: float) -> None:
        self._keep(self.waiting, (session_id, speaker), end_ms)

    def take(self, session_id: str, speaker: str, start_ms: float) -> bool:
        """Whether a lone name is waiting for this line. Either way this was the next line."""
        end_ms = self.waiting.pop((session_id, speaker), None)
        return end_ms is not None and -WAKE_OVERLAP_MS <= start_ms - end_ms <= WAKE_WINDOW_MS

    def cooling(self, session_id: str, person_id: str | None, end_ms: float) -> bool:
        last = self.fired.get((session_id, person_id))
        return last is not None and abs(end_ms - last) < WAKE_COOLDOWN_MS

    def fire(self, session_id: str, person_id: str | None, end_ms: float) -> None:
        self._keep(self.fired, (session_id, person_id), end_ms)
