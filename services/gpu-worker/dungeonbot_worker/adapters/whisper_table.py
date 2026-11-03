"""Whisper backend of the multi-phone table pipeline (docs/TABLE_PIPELINE.md section 5).

TableWhisper wraps faster-whisper (imported lazily: this module loads without torch/faster_whisper),
MockTableASR is a deterministic stand-in for tests/replays, build_prompt builds the Whisper
initial_prompt and hallucination_reason spots the usual Whisper outputs on silence/noise.
Never log audio or transcripts.
"""
from __future__ import annotations

import re
import threading
import time
import unicodedata
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np

SAMPLE_RATE = 16000
TEMPERATURE_FALLBACK = (0.0, 0.2, 0.4, 0.6)

# Whisper's initial_prompt holds at most 224 tokens: stay well under (~3.5 chars/token in French).
PROMPT_MAX_CHARS = 800
CAMPAIGN_MAX_CHARS = 700
SPEAKER_CONTEXT_MAX_CHARS = 200
DISFLUENCY_PROMPT = "Euh, ben, du coup… je sais pas, hein, on y va ?"

# Normalized (lowercase, no accents, no punctuation) phrases Whisper invents on silence / noise.
HALLUCINATION_PHRASES: tuple[str, ...] = (
    "sous titrage st 501",
    "sous titrage st",
    "sous titres realises par la communaute d amara org",
    "sous titres realises par la communaute d amara",
    "sous titres par amara org",
    "amara org",
    "sous titrage societe radio canada",
    "sous titrage radio canada",
    "sous titrage fr",
    "sous titres fr",
    "sous titrage mfp",
    "sous titrage cfpj",
    "sous titres realises para",
    "merci d avoir regarde",
    "merci d avoir regarde cette video",
    "merci d avoir visionne cette video",
    "abonnez vous",
    "n oubliez pas de vous abonner",
    "like et abonne toi",
    "a bientot pour une nouvelle video",
    "thank you for watching",
    "thanks for watching",
    "thank you for watching this video",
    "please subscribe",
    "subscribe to my channel",
    "see you in the next video",
    "subtitles by the amara org community",
    "www youtube com",
)
# Whole-text matches only (short phrases that are legitimate inside real sentences).
HALLUCINATION_EXACT: tuple[str, ...] = (
    "merci de votre attention",
    "merci a tous et a la prochaine",
    "a la prochaine",
    "abonne toi",
    "see you next time",
    "subtitles by",
    "transcription by",
    "merci",
    "merci beaucoup",
    "au revoir",
    "bye",
    "bye bye",
    "thank you",
    "thanks",
    "you",
    "okay",
    "sous titres",
    "sous titrage",
    "musique",
    "music",
    "applaudissements",
    "silence",
    "rires",
)
_MUSIC_CHARS = set("♪♫♬♩🎵🎶")
_COMPRESSION_MAX = 2.4          # gzip ratio above which a text is a loop (Whisper's own threshold)
_COMPRESSION_MIN_BYTES = 80     # the ratio is meaningless on short texts
_MAX_WORDS_PER_S = 7.0
_MIN_AUDIO_S_FOR_RATE = 0.3
_REPEAT_MIN = 4
_REPEAT_MAX_NGRAM = 4


@dataclass
class RawASR:
    text: str
    segments: list[tuple[float, float, str, float, float]]   # start_s, end_s, text, avg_logprob, no_speech_prob
    words: list[tuple[float, float, str, float]] | None      # start_s, end_s, word, probability
    avg_logprob: float | None                                 # duration-weighted over segments
    no_speech_prob: float | None                              # max over segments
    language: str | None


# --------------------------------------------------------------------------------------------------
# Backends
# --------------------------------------------------------------------------------------------------

def _aggregate(segments: list[tuple[float, float, str, float, float]]) -> tuple[float | None, float | None]:
    if not segments:
        return None, None
    weights = [max(end - start, 1e-3) for start, end, *_ in segments]
    avg = sum(w * seg[3] for w, seg in zip(weights, segments, strict=True)) / sum(weights)
    return float(avg), float(max(seg[4] for seg in segments))


def _as_float32(audio: Any) -> np.ndarray:
    array = np.asarray(audio)
    if array.dtype != np.float32:
        array = array.astype(np.float32)
    return np.ascontiguousarray(array.reshape(-1))


class TableWhisper:
    """faster-whisper model shared by `num_workers` concurrent transcribe() calls."""

    def __init__(self, model: str, compute_type: str, num_workers: int, language: str | None,
                 device: str = "cuda"):
        from faster_whisper import WhisperModel  # lazy: heavy, needs torch/ctranslate2

        self.model_name = model
        self.compute_type = compute_type
        self.num_workers = max(1, int(num_workers))
        self.language = None if language in (None, "", "auto") else language
        self.device = device
        self.model_id = f"faster-whisper:{model}/{compute_type}"
        self.model = WhisperModel(model, device=device, compute_type=compute_type,
                                  num_workers=self.num_workers)

    def warmup(self) -> None:
        """One second of silence through the model (CUDA kernels, tokenizer): first real job is not slower."""
        self.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32), prompt=None, beam_size=1,
                        temperature_fallback=False, word_timestamps=False)

    def transcribe(self, audio: np.ndarray, *, prompt: str | None, beam_size: int,
                   temperature_fallback: bool, word_timestamps: bool) -> RawASR:
        segments_iter, info = self.model.transcribe(
            _as_float32(audio),
            language=self.language,
            beam_size=max(1, int(beam_size)),
            temperature=list(TEMPERATURE_FALLBACK) if temperature_fallback else 0.0,
            initial_prompt=prompt or None,
            vad_filter=False,
            condition_on_previous_text=False,
            word_timestamps=word_timestamps,
        )
        segments: list[tuple[float, float, str, float, float]] = []
        words: list[tuple[float, float, str, float]] | None = [] if word_timestamps else None
        for seg in segments_iter:  # the generator does the decoding: consume it in this worker thread
            segments.append((float(seg.start), float(seg.end), seg.text.strip(), float(seg.avg_logprob),
                             float(seg.no_speech_prob)))
            if words is not None and getattr(seg, "words", None):
                words.extend((float(w.start), float(w.end), w.word, float(w.probability)) for w in seg.words)
        avg_logprob, no_speech = _aggregate(segments)
        text = " ".join(seg[2] for seg in segments if seg[2]).strip()
        return RawASR(text, segments, words, avg_logprob, no_speech, getattr(info, "language", None))


class MockTableASR:
    """Deterministic backend without any heavy import (tests, demo, `replay_table.py --asr mock`).

    `text` may be a string, or a callable(audio, prompt) -> str; default is f"mock {duration:.1f}s".
    `delay_s` (+ `delay_per_audio_s` x duration) sleeps in the calling thread to emulate GPU time.
    """

    def __init__(self, model: str = "mock", compute_type: str = "mock", num_workers: int = 1,
                 language: str | None = "fr", device: str = "cpu", *,
                 text: str | Callable[[np.ndarray, str | None], str] | None = None,
                 delay_s: float = 0.0, delay_per_audio_s: float = 0.0, avg_logprob: float = -0.25,
                 no_speech_prob: float = 0.02):
        self.model_name, self.compute_type, self.num_workers = model, compute_type, max(1, int(num_workers))
        self.language = None if language in (None, "", "auto") else language
        self.device = device
        self.model_id = f"mock:{model}/{compute_type}"
        self.text, self.delay_s, self.delay_per_audio_s = text, delay_s, delay_per_audio_s
        self.avg_logprob, self.no_speech_prob = avg_logprob, no_speech_prob
        self.calls = 0
        self.last_prompt: str | None = None
        self._lock = threading.Lock()

    def warmup(self) -> None:
        pass

    def transcribe(self, audio: np.ndarray, *, prompt: str | None, beam_size: int,
                   temperature_fallback: bool, word_timestamps: bool) -> RawASR:
        samples = np.asarray(audio).reshape(-1)
        duration = len(samples) / SAMPLE_RATE
        with self._lock:
            self.calls += 1
            self.last_prompt = prompt
        wait = self.delay_s + self.delay_per_audio_s * duration
        if wait > 0:
            time.sleep(wait)
        if callable(self.text):
            text = self.text(samples, prompt)
        elif self.text is not None:
            text = self.text
        else:
            text = f"mock {duration:.1f}s"
        text = text.strip()
        if not text:
            return RawASR("", [], [] if word_timestamps else None, None, None, self.language)
        segments = [(0.0, duration, text, self.avg_logprob, self.no_speech_prob)]
        words = None
        if word_timestamps:
            tokens = text.split()
            step = duration / len(tokens)
            words = [(i * step, (i + 1) * step, tok, 0.9) for i, tok in enumerate(tokens)]
        return RawASR(text, segments, words, self.avg_logprob, self.no_speech_prob, self.language)


# --------------------------------------------------------------------------------------------------
# Prompt
# --------------------------------------------------------------------------------------------------

def _clean(item: str) -> str:
    return re.sub(r"\s+", " ", str(item or "")).strip(" ,;.\t\r\n")


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        item = _clean(item)
        key = item.casefold()
        if item and key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _fit_items(items: list[str], budget: int) -> list[str]:
    """Longest prefix of `items` whose ", "-joined length fits in `budget` (whole items only)."""
    out: list[str] = []
    used = 0
    for item in items:
        extra = len(item) + (2 if out else 0)
        if used + extra > budget:
            break
        out.append(item)
        used += extra
    return out


def _truncate_words(text: str, limit: int, *, keep_end: bool = False) -> str:
    """Cut on a word boundary: keep the start (default) or the end of `text` within `limit` chars."""
    text = _clean(text)
    if len(text) <= limit:
        return text
    if keep_end:
        cut = text[-limit:]
        space = cut.find(" ")
        return cut[space + 1:].strip() if 0 <= space < len(cut) - 1 else cut.strip()
    cut = text[:limit]
    space = cut.rfind(" ")
    return (cut[:space] if space > 0 else cut).rstrip(" ,;")


def _campaign_sentence(names: list[str], characters: list[str], dictionary: list[str], limit: int) -> str:
    names, characters = _dedupe(names), _dedupe(characters)
    taken = {n.casefold() for n in names} | {c.casefold() for c in characters}
    lexicon = [w for w in _dedupe(dictionary) if w.casefold() not in taken]
    if not (names or characters or lexicon):
        return ""
    sentence = "Table de jeu de rôle"
    for label, items in (("Joueurs", names), ("Personnages", characters), ("Lexique", lexicon)):
        if not items:
            continue
        head = f". {label} : "
        room = limit - len(sentence) - len(head) - 1
        fitted = _fit_items(items, room)
        if not fitted:
            break
        sentence += head + ", ".join(fitted)
        if len(fitted) < len(items):
            break  # budget exhausted inside this section: do not start the next one
    if sentence == "Table de jeu de rôle":
        return ""
    return sentence + "."


def build_prompt(mode: str, *, names: list[str], characters: list[str], dictionary: list[str],
                 speaker_context: str | None) -> str | None:
    """Whisper initial_prompt (<= ~800 chars, < 224 tokens); None when mode is "off"/unknown or nothing to say.

    campaign = names / characters / lexicon, disfluency = a natural disfluent French sentence,
    both = disfluency + campaign; speaker_context (last line of the same speaker) is appended.
    """
    if mode not in ("campaign", "disfluency", "both"):
        return None
    parts: list[str] = []
    if mode in ("disfluency", "both"):
        parts.append(DISFLUENCY_PROMPT)
    if mode in ("campaign", "both"):
        sentence = _campaign_sentence(list(names or []), list(characters or []), list(dictionary or []),
                                      CAMPAIGN_MAX_CHARS)
        if sentence:
            parts.append(sentence)
    context = _clean(speaker_context or "")
    if context:
        room = min(SPEAKER_CONTEXT_MAX_CHARS, PROMPT_MAX_CHARS - len(" ".join(parts)) - 1)
        if room >= 20:
            parts.append(_truncate_words(context, room, keep_end=True))
    prompt = " ".join(parts).strip()
    if len(prompt) > PROMPT_MAX_CHARS:
        prompt = _truncate_words(prompt, PROMPT_MAX_CHARS)
    return prompt or None


# --------------------------------------------------------------------------------------------------
# Hallucination filter
# --------------------------------------------------------------------------------------------------

def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[^\w\s]|_", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _has_repeated_ngram(tokens: list[str]) -> bool:
    """True when a short n-gram (1-4 words) repeats >= 4 times in a row over most of the text."""
    total = len(tokens)
    for n in range(1, _REPEAT_MAX_NGRAM + 1):
        if total < _REPEAT_MIN * n:
            continue
        run = longest = 0
        for i in range(total - n):
            run = run + 1 if tokens[i] == tokens[i + n] else 0
            longest = max(longest, run)
        # `longest` consecutive matches = longest + n tokens covered by (longest/n + 1) repeats
        if longest >= (_REPEAT_MIN - 1) * n and longest + n >= 0.6 * total:
            return True
    return False


def hallucination_reason(text: str, avg_logprob: float | None, no_speech_prob: float | None,
                         audio_s: float, *, no_speech_drop: float, logprob_drop: float,
                         compression_ratio: float | None = None) -> str | None:
    """Short reason when `text` looks like a Whisper hallucination on silence/noise, else None."""
    raw = (text or "").strip()
    if not raw:
        return "empty"
    if any(ch in _MUSIC_CHARS for ch in raw):
        return "music"
    if re.fullmatch(r"[\s.…·,;:!?\-–—'\"()\[\]*]+", raw):
        return "punctuation"
    norm = _normalize(raw)
    if not norm:
        return "empty"
    if norm in HALLUCINATION_EXACT:
        return "stock_phrase"
    for phrase in HALLUCINATION_PHRASES:
        if phrase in norm and (len(norm) <= len(phrase) + 25):
            return "stock_phrase"
    tokens = norm.split()
    if _has_repeated_ngram(tokens):
        return "repetition"
    if compression_ratio is not None and compression_ratio > _COMPRESSION_MAX:
        return "compression"
    encoded = raw.encode("utf-8")
    if len(encoded) >= _COMPRESSION_MIN_BYTES and len(encoded) / len(zlib.compress(encoded)) > _COMPRESSION_MAX:
        return "compression"
    if no_speech_prob is not None and avg_logprob is not None \
            and no_speech_prob >= no_speech_drop and avg_logprob < logprob_drop:
        return "no_speech"
    if audio_s >= _MIN_AUDIO_S_FOR_RATE and len(tokens) / audio_s > _MAX_WORDS_PER_S:
        return "too_fast"
    return None
