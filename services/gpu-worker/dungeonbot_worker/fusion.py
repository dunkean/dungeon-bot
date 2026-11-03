import re
from collections import defaultdict, deque
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from time import monotonic

import numpy as np

from .adapters.voice import normalize


@dataclass
class TurnEvidence:
    utterance_id: str
    stream_id: str
    start_ms: float
    end_ms: float
    text: str
    model_id: str
    audio: np.ndarray
    embedding: np.ndarray | None
    person_id: str | None
    speaker_confidence: float
    quality: dict
    sources: list[dict]
    overlap: bool = False
    merged_ids: list[str] = field(default_factory=list)
    retained_at: float = field(default_factory=monotonic)
    diarization: dict = field(default_factory=dict)
    # "voiceprint" | "phone_level" | None
    attribution: str | None = None
    # Phones whose TRANSCRIBED speech is part of this utterance (empty fragments excluded).
    text_streams: set | None = None
    # Speech level (dB) of this utterance on each phone that heard it.
    levels: dict = field(default_factory=dict)
    # Union of the time spans of every merged hypothesis (matching only; audio keeps start/end).
    span: tuple | None = None


def temporal_overlap(a, b):
    intersection = max(0, min(a.end_ms, b.end_ms) - max(a.start_ms, b.start_ms))
    return intersection / max(1, min(a.end_ms - a.start_ms, b.end_ms - b.start_ms))


def span_overlap(a, b):
    """Like temporal_overlap, on the union span of everything already merged into a turn."""
    a0, a1 = a.span or (a.start_ms, a.end_ms)
    b0, b1 = b.span or (b.start_ms, b.end_ms)
    intersection = max(0, min(a1, b1) - max(a0, b0))
    return intersection / max(1, min(a1 - a0, b1 - b0))


def correlation(a, b, max_lag_ms=80):
    """Common-timeline waveform correlation allowing bounded acoustic/device delays.

    Downsample here only for a correlation feature, never for ASR input. Searching
    lags is bounded to 80ms and does not silently move transcript timestamps.
    """
    origin = max(a.start_ms, b.start_ms)
    duration = min(a.end_ms, b.end_ms) - origin
    if duration < 200:
        return 0.0
    start_a = round((origin - a.start_ms) * 16)
    start_b = round((origin - b.start_ms) * 16)
    count = round(duration * 16)
    # Anti-alias before feature decimation. Without this, a fractional millisecond
    # anchor difference can destroy correlation even for identical recordings.
    positions = np.arange(-31, 32)
    kernel = np.sinc(2 * (800 / 16000) * positions) * np.hamming(63)
    kernel /= kernel.sum()
    slice_a = a.audio[start_a:start_a + count]
    slice_b = b.audio[start_b:start_b + count]
    if min(len(slice_a), len(slice_b)) < len(kernel):
        return 0.0
    x = np.convolve(slice_a.astype(np.float64), kernel, mode="valid")[::8]
    y = np.convolve(slice_b.astype(np.float64), kernel, mode="valid")[::8]
    count = min(len(x), len(y))
    x, y = x[:count], y[:count]
    if count < 100:
        return 0.0
    x -= x.mean()
    y -= y.mean()
    max_lag = min(count // 4, int(max_lag_ms * 2))
    # FFT correlation and cumulative energies avoid hundreds of BLAS calls per
    # pair. Small dot/norm calls can spawn large thread pools and block capture.
    size = 1 << (2 * count - 1).bit_length()
    numerators = np.fft.irfft(np.fft.rfft(x, size) * np.conj(np.fft.rfft(y, size)), size)
    lags = np.arange(-max_lag, max_lag + 1)
    energy_x = np.concatenate(([0.0], np.cumsum(x * x)))
    energy_y = np.concatenate(([0.0], np.cumsum(y * y)))
    norm_x = energy_x[count + np.minimum(0, lags)] - energy_x[np.maximum(0, lags)]
    norm_y = energy_y[count - np.maximum(0, lags)] - energy_y[np.maximum(0, -lags)]
    denominator = np.sqrt(np.maximum(0, norm_x * norm_y))
    usable = denominator > 1e-8
    if not usable.any():
        return 0.0
    scores = np.abs(numerators[lags % size][usable] / denominator[usable])
    return min(1.0, float(scores.max()))


WORD = re.compile(r"\w+", re.UNICODE)


def words(text):
    return WORD.findall((text or "").lower())


def containment(part, whole):
    """Share of the words of `part` found, in order, in `whole`."""
    wp, ww = words(part), words(whole)
    if not wp or not ww:
        return 0.0
    matcher = SequenceMatcher(None, wp, ww, autojunk=False)
    return sum(block.size for block in matcher.get_matching_blocks()) / len(wp)


def text_similarity(a, b):
    """Word-level similarity robust to different segmentations of the same speech.

    Table phones cut the same sentence at slightly different places, so besides the global
    ratio we accept containment of the shorter hypothesis (when it has a few words).
    """
    wa, wb = words(a), words(b)
    if not wa or not wb:
        return 0.0
    matcher = SequenceMatcher(None, wa, wb, autojunk=False)
    ratio = matcher.ratio()
    shorter = min(len(wa), len(wb))
    if shorter >= 3:
        matched = sum(block.size for block in matcher.get_matching_blocks())
        ratio = max(ratio, matched / shorter)
    return ratio


def level_db(audio):
    if audio is None or not len(audio):
        return -120.0
    return float(10 * np.log10(np.mean(np.square(audio.astype(np.float64))) + 1e-12))


def source_quality(turn):
    # Prefer less noisy/clipped/overlapped sources. Never choose solely by loudness.
    return (
        turn.quality.get("snr_estimate", 0)
        - 100 * turn.quality.get("clipping", 0)
        - 20 * int(turn.overlap)
        + 5 * turn.speaker_confidence
    )


def better(a, b):
    """Pick the hypothesis whose text should represent the merged utterance."""
    wa, wb = len(words(a.text)), len(words(b.text))
    if bool(wa) != bool(wb):
        return a if wa else b
    if wa and wb and min(wa, wb) < 0.6 * max(wa, wb):
        return a if wa > wb else b  # one phone only caught part of the sentence
    return a if source_quality(a) > source_quality(b) else b


class Fusion:
    """Session-wide dedupe of the same speech heard by several phones on the table.

    Every phone hears everybody, so each utterance arrives once per phone. Duplicates are
    recognised by overlapping time and matching words; voiceprints only VETO a merge when
    both sides clearly carry different voices. Empty overlap fragments are absorbed by the
    transcribed utterance they overlap.
    """

    def __init__(self, config):
        self.config = config
        self.recent: list[TurnEvidence] = []
        self.stream_levels: dict[str, deque] = defaultdict(lambda: deque(maxlen=300))
        self.owners: dict[str, str] = {}
        # Extra ids absorbed by the last fuse() besides the returned superseded one.
        self.absorbed: list[str] = []

    def prune(self):
        self.recent = [
            turn
            for turn in self.recent
            if monotonic() - turn.retained_at < self.config.fusion_finalize_retention_seconds
        ]

    def text_streams(self, turn):
        return turn.text_streams if turn.text_streams is not None else (
            {turn.stream_id} if turn.text.strip() else set())

    def match(self, current, incoming):
        """Return a duplicate score in [0, 1] or None when the two turns must stay apart."""
        overlap = span_overlap(current, incoming)
        if overlap < self.config.fusion_min_time_overlap:
            return None
        if current.person_id and incoming.person_id and current.person_id != incoming.person_id:
            return None
        if current.embedding is not None and incoming.embedding is not None:
            voice = float(normalize(current.embedding) @ normalize(incoming.embedding))
            if voice < self.config.fusion_voice_veto_cosine:
                return None
        has_current, has_incoming = bool(current.text.strip()), bool(incoming.text.strip())
        if has_current and has_incoming:
            if incoming.stream_id in self.text_streams(current):
                # Two transcribed turns of one phone are distinct speech, unless this phone cut in
                # two a sentence that ANOTHER phone transcribed whole: then the fragment is inside
                # the retained text and is only a duplicate piece of it.
                if current.stream_id == incoming.stream_id or overlap < 0.8:
                    return None
                piece = containment(incoming.text, current.text)
                if len(words(incoming.text)) < 2 or piece < self.config.fusion_min_text_similarity:
                    return None
                return 0.5 * min(overlap, piece)
            similarity = text_similarity(current.text, incoming.text)
            if similarity < self.config.fusion_min_text_similarity:
                return None
            return min(overlap, similarity)
        if not has_current and not has_incoming:
            return None
        # One side is an empty overlap fragment: absorb it only when ANOTHER phone transcribed the
        # speech it overlaps. On its own phone it stays an explicit unresolved second voice.
        text_side, empty_side = (current, incoming) if has_current else (incoming, current)
        empty_streams = {source["stream_id"] for source in empty_side.sources}
        if empty_streams & self.text_streams(text_side):
            return None
        return overlap * 0.5

    def fuse(self, incoming):
        self.prune()
        if incoming.person_id and incoming.attribution is None:
            incoming.attribution = "voiceprint"  # identities set upstream come from voiceprint matching
        if incoming.text_streams is None:
            incoming.text_streams = {incoming.stream_id} if incoming.text.strip() else set()
        if incoming.text.strip():
            self.stream_levels[incoming.stream_id].append(level_db(incoming.audio))
        incoming.levels.setdefault(incoming.stream_id, level_db(incoming.audio))
        incoming.span = incoming.span or (incoming.start_ms, incoming.end_ms)
        self.absorbed = []
        # Only a short finalization horizon keeps waveform/embedding material in memory.
        self.recent = [
            turn for turn in self.recent if turn.end_ms >= incoming.start_ms - self.config.fusion_window_ms
        ]
        self.recent = self.recent[-100:]
        best, best_score = None, 0.0
        for current in self.recent:
            score = self.match(current, incoming)
            if score is not None and score > best_score:
                best, best_score = current, score
        if best is None:
            self.attribute(incoming)
            self.recent.append(incoming)
            self.sweep(incoming)
            return incoming, None
        current = best
        self.merge(current, incoming, best_score)
        self.sweep(current)
        return current, incoming.utterance_id

    def sweep(self, canonical):
        """Absorb other retained turns that now duplicate `canonical` (out-of-order arrivals).

        Ids end up in self.absorbed; the caller publishes one superseded event per id.
        """
        if not canonical.text.strip():
            return
        for other in list(self.recent):
            if other is canonical:
                continue
            score = self.match(canonical, other)
            if score is None:
                continue
            self.recent.remove(other)
            self.merge(canonical, other, score)
            self.absorbed.append(other.utterance_id)
            self.absorbed.extend(other.merged_ids)

    def merge(self, current, incoming, best_score):
        same_device = incoming.stream_id in {source["stream_id"] for source in current.sources}
        piece = same_device and bool(incoming.text.strip()) and bool(current.text.strip())
        ids = current.merged_ids + [incoming.utterance_id]
        sources = current.sources + incoming.sources
        # A same-phone fragment of a sentence transcribed whole elsewhere never replaces the text.
        chosen = current if piece else better(incoming, current)
        other = current if chosen is incoming else incoming
        voiceprint = max((current, incoming), key=lambda t: (t.attribution == "voiceprint", t.speaker_confidence))
        current.text, current.model_id = chosen.text, chosen.model_id
        current.audio = chosen.audio
        current.embedding = chosen.embedding if chosen.embedding is not None else other.embedding
        current.stream_id = chosen.stream_id
        # Keep timing consistent with the retained audio (correlation slices audio by these bounds).
        current.start_ms, current.end_ms = chosen.start_ms, chosen.end_ms
        current.quality = chosen.quality
        current.diarization = chosen.diarization or other.diarization
        # An empty fragment of the SAME phone is a second voice the merged text cannot contain.
        current.overlap = (chosen.overlap and other.overlap) or (same_device and not piece)
        if voiceprint.attribution == "voiceprint":
            current.person_id, current.speaker_confidence = voiceprint.person_id, voiceprint.speaker_confidence
            current.attribution = "voiceprint"
        else:
            current.person_id, current.speaker_confidence, current.attribution = None, 0.0, None
        current.text_streams = self.text_streams(current) | incoming.text_streams
        current.levels = {**incoming.levels, **current.levels}
        for source in sources:
            source["is_primary"] = source["stream_id"] == chosen.stream_id
            source["duplicate_score"] = round(float(best_score), 3)
        current.sources, current.merged_ids = sources, ids
        current.span = (min(current.span[0], incoming.span[0]), max(current.span[1], incoming.span[1]))
        self.attribute(current)

    def attribute(self, turn):
        """Fallback attribution to the owner of the dominant phone (gain-calibrated level).

        Only when no voiceprint matched, at least two phones heard the utterance, and the
        dominant phone stands out by a margin. Always marked for review.
        """
        if turn.attribution == "voiceprint" or not self.config.phone_owner_attribution:
            return
        turn.person_id, turn.speaker_confidence, turn.attribution = None, 0.0, None
        relative = {}
        for stream, level in turn.levels.items():
            history = self.stream_levels.get(stream)
            owner = self.owners.get(stream)
            if not owner or not history or len(history) < 5:
                continue
            relative[stream] = level - float(np.median(history))
        if len(relative) < 2:
            return
        ranked = sorted(relative.items(), key=lambda item: item[1], reverse=True)
        margin = ranked[0][1] - ranked[1][1]
        if margin < self.config.phone_owner_min_margin_db:
            return
        turn.person_id = self.owners[ranked[0][0]]
        turn.speaker_confidence = round(min(0.5, margin / 24), 3)
        turn.attribution = "phone_level"

    def set_owner(self, stream_id, person_id, candidates):
        # Only consented, enrolled participants may be attributed (same rule as voiceprints).
        if person_id and any(c.get("person_id") == person_id for c in candidates):
            self.owners[stream_id] = person_id
        else:
            self.owners.pop(stream_id, None)

    def revoke(self, person_id):
        for stream, owner in list(self.owners.items()):
            if owner == person_id:
                self.owners.pop(stream)
        for turn in self.recent:
            if turn.person_id == person_id:
                turn.embedding = None
                turn.person_id = None
                turn.attribution = None
