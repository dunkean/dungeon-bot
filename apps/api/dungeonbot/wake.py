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
6. Anything else, a plain statement after a comma included, is table talk.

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
    r"|[^\W\d_]+-(?:t-)?(?:je|tu|il|elle|on|nous|vous|ils|elles|moi)\b)(?:\b|(?<='))")


def fold(text: str) -> str:
    """Lowercase, without accents."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def compact(text: str) -> str:
    return re.sub(r"[\s-]+", "", fold(text))


@dataclass(frozen=True)
class WakeCall:
    kind: Literal["name", "init", "rule"]
    text: str = ""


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
    if _UNAMBIGUOUS.match(opening):
        return True
    return paused and (rest.rstrip().endswith("?") or bool(_WEAK.match(opening)))


def read_request(rest: str, paused: bool) -> WakeCall | None:
    if is_initiative(rest):
        return WakeCall("init", rest)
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
