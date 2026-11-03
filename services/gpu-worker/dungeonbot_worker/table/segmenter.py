"""Speaker tracks of the table pipeline: one open track per active speaker on the COMMON timeline.

Input per 20 ms slot (from the engine): the active keys of the presence model (person id, or ANON for
speech nobody explains) with their frame posteriors, and the per-phone level / SNR rows. A track:
- opens after seg_min_speech_ms of activity of its key (before that it is "pending", invisible);
- closes after seg_silence_ms of ITS key's silence (others may keep talking: A keeps talking while B
  interjects -> two overlapping tracks; silent frames while somebody else talks count half, since the
  other voice may mask A on the phones);
- at seg_max_s it is split at the lowest-energy frame of its best phone within the last
  seg_split_search_ms; the next part starts seg_split_overlap_ms before the cut (shared audio, words
  inside it are dropped from the second part by the engine with word timestamps);
- is dropped if shorter than seg_min_keep_ms; anonymous tracks exist only if seg_anonymous.
Phone selection on close: rank by the track's median SNR (frames where the key was active, without
overlap when there are enough of them; during overlap the person's expected relative level from the
presence model is added); alternatives = next phones whose median SNR is within asr_alt_max_gap_db of
the best, up to asr_streams phones in total. Numbers only (no audio here); bounded by seg_max_s.
"""
from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .levels import SLOT_MS
from .presence import ANON

MASKED_SILENCE_WEIGHT = 0.5   # a silent frame while someone else talks counts half
ANON_JOIN_PROB = 0.3          # anonymous speech joins an open person track if presence gives them this
OVERLAP_MIN_FRAMES = 8        # 160 ms of simultaneous speech marks the track as overlap
OVERLAP_MIN_SHARE = 0.10      # ... and at least 10 % of its active frames
MIN_PHONE_COVERAGE = 0.5      # a phone missing more than half of the track is not a candidate
MIN_CLEAN_FRAMES = 10         # use non-overlap frames for phone stats when at least this many
MAX_TRACK_SLOTS = 26 * 1000 // SLOT_MS   # hard bound (seg_max_s <= 25 s)
# Voice continuity: tracks are VOICES, not person keys. The frame estimate of WHO speaks flickers
# (A -> B -> A inside one sentence); keying tracks by person turned each flicker into a duplicate
# track attributed to the wrong person. A frame's active person first joins the open track already
# attributed to them, else the most recent open track that was active less than CONTINUITY_MS ago
# (same voice, the estimate flickered), else a new track. A different person sustained for
# SWITCH_MS inside one track (a real turn change without pause) splits the track at the switch.
CONTINUITY_MS = 160
SWITCH_MS = 700


def ms_to_slots(ms: float) -> int:
    return max(0, int(round(float(ms) / SLOT_MS)))


@dataclass
class Track:
    track_id: str
    utterance_id: str
    key: str                      # person id or ANON
    start_slot: int               # first slot of this part (inclusive)
    last_active: int
    part: int = 1
    shared_slots: int = 0         # slots at the start of this part shared with the previous part
    opened: bool = False
    active_frames: int = 0
    overlap_frames: int = 0
    silence: float = 0.0
    post_sum: dict[str | None, float] = field(default_factory=dict)
    post_frames: int = 0
    levels: list[np.ndarray] = field(default_factory=list)   # one row (M,) per slot from start_slot
    snrs: list[np.ndarray] = field(default_factory=list)
    active: list[bool] = field(default_factory=list)
    overlap: list[bool] = field(default_factory=list)
    calibration: str | None = None   # calibration step id when the track was attributed by calibration
    # running turn-change detection: another person dominating this voice since switch_index
    switch_key: str | None = None
    switch_index: int = 0
    switch_frames: int = 0
    switch_post: dict[str | None, float] = field(default_factory=dict)
    # engine bookkeeping (partials)
    last_partial_slot: int = -10**9
    partial_running: bool = False
    partial_emitted: bool = False

    @property
    def person_id(self) -> str | None:
        """Dominant person of the voice so far (mean frame posterior), None if nobody is identified."""
        people = {k: v for k, v in self.post_sum.items() if k is not None and k != ANON}
        if not people:
            return None
        best = max(people, key=lambda k: people[k])
        return best if people[best] > 0 else None

    @property
    def end_slot(self) -> int:
        return self.last_active + 1

    def posterior(self) -> dict[str | None, float]:
        if not self.post_frames:
            return {self.person_id: 1.0}
        return {k: v / self.post_frames for k, v in self.post_sum.items()}


@dataclass
class PhoneStat:
    stream_id: str
    level_db: float
    snr_db: float
    noise_db: float
    coverage: float
    score: float


@dataclass
class ClosedTrack:
    track_id: str
    utterance_id: str
    person_id: str | None
    part: int
    last_part: bool
    start_slot: int
    end_slot: int                 # exclusive, end of speech
    audio_start_slot: int
    audio_end_slot: int
    shared_slots: int             # slots at the start of the audio shared with the previous part
    speech_frames: int
    overlap: bool
    overlap_frames: int
    posterior: dict[str | None, float]
    phones: list[PhoneStat]       # ranked, best first (only candidates with enough coverage)
    best_stream_id: str | None
    alt_stream_ids: list[str]
    calibration: str | None = None
    partial_emitted: bool = False

    @property
    def start_ms(self) -> float:
        return self.start_slot * SLOT_MS

    @property
    def end_ms(self) -> float:
        return self.end_slot * SLOT_MS

    @property
    def split(self) -> bool:
        return self.part > 1 or not self.last_part

    def levels_for_learning(self) -> dict[str, tuple[float, float]]:
        return {p.stream_id: (p.level_db, p.noise_db) for p in self.phones}


@dataclass
class SegmenterOutput:
    opened: list[Track] = field(default_factory=list)
    closed: list[ClosedTrack] = field(default_factory=list)
    dropped: int = 0


class Segmenter:
    def __init__(self, tuning: Any, phones: list[str] | None = None,
                 expected_db: Callable[[str], dict[str, float] | None] | None = None):
        self.tuning = tuning
        self.phones: list[str] = list(phones or [])
        self.expected_db = expected_db          # person -> {phone: expected dB relative to best}
        self.tracks: dict[str, Track] = {}
        self.dropped_short = 0
        self.splits = 0
        self.switches = 0
        self.slot: int | None = None
        self._voice_ids = 0

    # -- structure -----------------------------------------------------------------------------------

    def set_phones(self, phones: list[str]) -> None:
        """New phone order: remap the stored rows of the open tracks (new phones get NaN)."""
        phones = list(phones)
        if phones == self.phones:
            return
        index = [self.phones.index(p) if p in self.phones else -1 for p in phones]

        def remap(row: np.ndarray) -> np.ndarray:
            out = np.full(len(phones), np.nan, dtype=np.float32)
            for j, i in enumerate(index):
                if i >= 0:
                    out[j] = row[i]
            return out

        for track in self.tracks.values():
            track.levels = [remap(r) for r in track.levels]
            track.snrs = [remap(r) for r in track.snrs]
        self.phones = phones

    def open_tracks(self) -> list[Track]:
        return [t for t in self.tracks.values() if t.opened]

    def clear(self) -> None:
        self.tracks.clear()

    # -- per slot ------------------------------------------------------------------------------------

    def _resolve(self, active: dict[str, dict[str | None, float]]) -> dict[str, dict[str | None, float]]:
        """Anonymous speech joins an open person track the presence posterior points to; else ANON."""
        out = {k: v for k, v in active.items() if k != ANON}
        if ANON not in active:
            return out
        post = active[ANON]
        silence_limit = self.tuning.seg_silence_ms / SLOT_MS
        recent = [t for t in self.tracks.values() if t.person_id is not None and t.person_id not in out
                  and t.silence < silence_limit]
        if recent:
            best = max(recent, key=lambda t: post.get(t.person_id, 0.0))
            people = {k: v for k, v in post.items() if k is not None}
            top = max(people, key=lambda k: people[k]) if people else None
            if post.get(best.person_id, 0.0) >= ANON_JOIN_PROB or top == best.person_id:
                out[best.person_id] = post
                return out
        if self.tuning.seg_anonymous:
            out[ANON] = post
        return out

    def push(self, slot: int, active: dict[str, dict[str | None, float]], levels: np.ndarray,
             snrs: np.ndarray, *, calibration: str | None = None) -> SegmenterOutput:
        out = SegmenterOutput()
        self.slot = slot
        tuning = self.tuning
        active = self._resolve(active)
        overlap = len(active) > 1
        levels = np.asarray(levels, dtype=np.float32)
        snrs = np.asarray(snrs, dtype=np.float32)
        min_speech = max(1, ms_to_slots(tuning.seg_min_speech_ms))
        touched: set[str] = set()
        for key, post, track in self._associate(active, slot):
            if track is None:
                self._voice_ids += 1
                voice = f"voice-{self._voice_ids}"
                track = Track(uuid.uuid4().hex, str(uuid.uuid4()), voice, slot, slot)
                self.tracks[voice] = track
            touched.add(track.key)
            self._track_switch(track, key, post)
            track.levels.append(levels)
            track.snrs.append(snrs)
            track.active.append(True)
            track.overlap.append(overlap)
            track.active_frames += 1
            track.overlap_frames += overlap
            track.last_active = slot
            track.silence = 0.0
            for person, prob in post.items():
                track.post_sum[person] = track.post_sum.get(person, 0.0) + float(prob)
            track.post_frames += 1
            if calibration and track.calibration is None:
                track.calibration = calibration
            if not track.opened and track.active_frames >= min_speech:
                track.opened = True
                out.opened.append(track)
            if track.opened and track.switch_frames >= max(1, ms_to_slots(SWITCH_MS)):
                self._switch(track, slot, out)
                touched.add(next(reversed(self.tracks)))
        silence_slots = max(1, ms_to_slots(tuning.seg_silence_ms))
        for key in list(self.tracks):
            track = self.tracks[key]
            if key not in touched:
                track.levels.append(levels)
                track.snrs.append(snrs)
                track.active.append(False)
                track.overlap.append(False)
                track.silence += MASKED_SILENCE_WEIGHT if active else 1.0
                if track.silence >= silence_slots:
                    self._close(key, out)
                    continue
            if track.opened:
                self._maybe_split(track, slot, out)
            if len(track.active) > MAX_TRACK_SLOTS:   # safety net, never reached with valid tuning
                self._close(key, out)
        return out

    def close_all(self) -> SegmenterOutput:
        out = SegmenterOutput()
        for key in list(self.tracks):
            self._close(key, out)
        return out

    # -- closing / splitting -------------------------------------------------------------------------

    def _close(self, key: str, out: SegmenterOutput) -> None:
        track = self.tracks.pop(key)
        if not track.opened:
            return
        closed = self._finish(track, track.end_slot, last_part=True)
        if closed is None:
            out.dropped += 1
            self.dropped_short += 1
            return
        out.closed.append(closed)

    def _finish(self, track: Track, end_slot: int, *, last_part: bool) -> ClosedTrack | None:
        tuning = self.tuning
        n = max(0, end_slot - track.start_slot)
        if track.part > 1:  # tail of a split track: half the threshold (the words are already counted)
            if (n - track.shared_slots) * SLOT_MS < tuning.seg_min_keep_ms / 2:
                return None
        elif n * SLOT_MS < tuning.seg_min_keep_ms:
            return None
        active = np.array(track.active[:n], dtype=bool)
        overlap_mask = np.array(track.overlap[:n], dtype=bool)
        speech_frames = int(active.sum())
        overlap_frames = int((active & overlap_mask).sum())
        is_overlap = overlap_frames >= OVERLAP_MIN_FRAMES and overlap_frames >= OVERLAP_MIN_SHARE * max(1, speech_frames)
        phones = self.rank_phones(track, n, is_overlap)
        best = phones[0].stream_id if phones else None
        alts: list[str] = []
        if phones:
            limit = max(1, int(tuning.asr_streams))
            for stat in phones[1:]:
                if len(alts) + 1 >= limit:
                    break
                if phones[0].snr_db - stat.snr_db <= tuning.asr_alt_max_gap_db:
                    alts.append(stat.stream_id)
        pad = ms_to_slots(tuning.seg_pad_ms)
        audio_start = track.start_slot if track.part > 1 else track.start_slot - pad
        audio_end = end_slot + (pad if last_part else 0)
        return ClosedTrack(
            track.track_id, track.utterance_id, track.person_id, track.part, last_part, track.start_slot,
            end_slot, max(0, audio_start), audio_end, track.shared_slots if track.part > 1 else 0,
            speech_frames, is_overlap, overlap_frames, track.posterior(), phones, best, alts,
            track.calibration, track.partial_emitted,
        )

    def rank_phones(self, track: Track, n: int | None = None, is_overlap: bool = False) -> list[PhoneStat]:
        n = len(track.active) if n is None else n
        if n <= 0 or not self.phones:
            return []
        levels = np.array(track.levels[:n], dtype=np.float64).reshape(n, len(self.phones))
        snrs = np.array(track.snrs[:n], dtype=np.float64).reshape(n, len(self.phones))
        active = np.array(track.active[:n], dtype=bool)
        clean = active & ~np.array(track.overlap[:n], dtype=bool)
        rows = clean if clean.sum() >= MIN_CLEAN_FRAMES else active
        if not rows.any():
            rows = np.ones(n, dtype=bool)
        person = track.person_id
        expected = self.expected_db(person) if (self.expected_db and person and is_overlap) else None
        overlap_share = 1.0 - clean.sum() / max(1, active.sum())
        stats: list[PhoneStat] = []
        for j, phone in enumerate(self.phones):
            snr_col, level_col = snrs[rows, j], levels[rows, j]
            ok = np.isfinite(snr_col) & np.isfinite(level_col)
            coverage = float(ok.mean()) if len(ok) else 0.0
            if coverage < MIN_PHONE_COVERAGE:
                continue
            snr = float(np.median(snr_col[ok]))
            level = float(np.median(level_col[ok]))
            score = snr
            if expected and phone in expected and np.isfinite(expected[phone]):
                score += overlap_share * float(expected[phone])
            stats.append(PhoneStat(phone, level, snr, level - snr, coverage, score))
        stats.sort(key=lambda s: -s.score)
        return stats

    # -- voice association / turn changes ---------------------------------------------------------

    def _associate(self, active: dict[str, dict[str | None, float]], slot: int
                   ) -> list[tuple[str, dict[str | None, float], Track | None]]:
        """Map this frame's active keys (person or ANON) to open voice tracks (None = new track)."""
        if not active:
            return []
        continuity = max(1, ms_to_slots(CONTINUITY_MS))
        taken: set[str] = set()
        result: dict[str, Track | None] = {}
        keys = sorted(active, key=lambda k: (k == ANON, -max(active[k].values(), default=0.0)))
        for key in keys:  # 1) the voice already attributed to this person
            if key == ANON:
                continue
            for track in sorted(self.tracks.values(), key=lambda t: (t.silence, -t.last_active)):
                if track.key not in taken and track.person_id == key and track.calibration is None:
                    result[key] = track
                    taken.add(track.key)
                    break
        for key in keys:  # 2) continuity: a voice that was speaking a moment ago (estimate flicker)
            if key in result:
                continue
            for track in sorted(self.tracks.values(), key=lambda t: (t.silence, -t.last_active)):
                if track.key in taken or slot - track.last_active > continuity:
                    continue
                result[key] = track
                taken.add(track.key)
                break
            else:
                result[key] = None
        return [(key, active[key], result[key]) for key in keys]

    def _track_switch(self, track: Track, key: str, post: dict[str | None, float]) -> None:
        """Count frames where another person than the voice's dominant one is active."""
        dominant = track.person_id
        if key == ANON or dominant is None or key == dominant or track.calibration is not None:
            if key == dominant:
                track.switch_key, track.switch_frames, track.switch_post = None, 0, {}
            elif key == ANON and track.switch_key is not None:
                track.switch_frames += 0  # anonymous frames neither confirm nor cancel a switch
                for person, prob in post.items():
                    track.switch_post[person] = track.switch_post.get(person, 0.0) + float(prob)
            return
        if track.switch_key != key:
            track.switch_key, track.switch_index, track.switch_frames = key, len(track.active), 0
            track.switch_post = {}
        track.switch_frames += 1
        for person, prob in post.items():
            track.switch_post[person] = track.switch_post.get(person, 0.0) + float(prob)

    def _switch(self, track: Track, slot: int, out: SegmenterOutput) -> None:
        """Real turn change inside one voice track: close it where the new person started."""
        cut = track.switch_index
        min_keep = max(1, ms_to_slots(self.tuning.seg_min_keep_ms))
        moved = sum(1 for a in track.active[cut:] if a)
        if cut < min_keep:
            # the old part is too short to stand alone: the whole voice belongs to the new person
            for person, prob in track.switch_post.items():
                track.post_sum[person] = track.post_sum.get(person, 0.0) + 2.0 * float(prob)
            track.switch_key, track.switch_frames, track.switch_post = None, 0, {}
            return
        # posterior of the old part: without the frames that belong to the new speaker
        old_post = {k: max(0.0, v - track.switch_post.get(k, 0.0)) for k, v in track.post_sum.items()}
        new_post = dict(track.switch_post)
        track.post_sum, track.post_frames = old_post, max(1, track.post_frames - moved)
        closed = self._finish(track, track.start_slot + cut, last_part=True)
        if closed is not None:
            out.closed.append(closed)
            self.switches += 1
        else:
            out.dropped += 1
            self.dropped_short += 1
        self._voice_ids += 1
        voice = f"voice-{self._voice_ids}"
        new = Track(uuid.uuid4().hex, str(uuid.uuid4()), voice, track.start_slot + cut, track.last_active,
                    opened=moved >= max(1, ms_to_slots(self.tuning.seg_min_speech_ms)))
        new.levels, new.snrs = track.levels[cut:], track.snrs[cut:]
        new.active, new.overlap = track.active[cut:], track.overlap[cut:]
        new.active_frames = moved
        new.overlap_frames = int(sum(a and o for a, o in zip(new.active, new.overlap, strict=True)))
        new.post_sum, new.post_frames = new_post, max(1, moved)
        new.last_partial_slot = slot
        self.tracks.pop(track.key, None)
        self.tracks[voice] = new
        if new.opened:
            out.opened.append(new)

    def best_phone(self, track: Track) -> str | None:
        ranked = self.rank_phones(track)
        return ranked[0].stream_id if ranked else None

    def _maybe_split(self, track: Track, slot: int, out: SegmenterOutput) -> None:
        tuning = self.tuning
        length = slot - track.start_slot + 1
        if length * SLOT_MS < tuning.seg_max_s * 1000:
            return
        search = max(1, ms_to_slots(tuning.seg_split_search_ms))
        min_keep = max(1, ms_to_slots(tuning.seg_min_keep_ms))
        lo = max(track.shared_slots + min_keep, length - search)
        hi = length - 1                      # cut strictly before the current slot
        if hi <= lo:
            lo = max(1, hi - 1)
        ranked = self.rank_phones(track, length)
        j = self.phones.index(ranked[0].stream_id) if ranked else None
        if j is not None:
            energy = np.array([track.levels[i][j] for i in range(lo, hi)], dtype=np.float64)
            energy = np.where(np.isfinite(energy), energy, np.inf)
            # a frame where the speaker is inactive is a real pause: prefer it (-6 dB bonus)
            energy -= 6.0 * ~np.array(track.active[lo:hi], dtype=bool)
            cut = lo + int(np.argmin(energy)) if np.isfinite(energy).any() else hi
        else:
            cut = hi
        split_slot = track.start_slot + cut
        closed = self._finish(track, split_slot, last_part=False)
        if closed is not None:
            out.closed.append(closed)
            self.splits += 1
        overlap_slots = min(ms_to_slots(tuning.seg_split_overlap_ms), cut)
        keep = cut - overlap_slots
        part = Track(track.track_id, str(uuid.uuid4()), track.key, track.start_slot + keep, track.last_active,
                     part=track.part + 1 if closed is not None else track.part,
                     shared_slots=overlap_slots if closed is not None else 0, opened=True,
                     silence=track.silence, calibration=track.calibration)
        if closed is None:  # first part too short to keep (cannot happen with valid tuning): keep the id
            part.utterance_id = track.utterance_id
        part.levels, part.snrs = track.levels[keep:], track.snrs[keep:]
        part.active, part.overlap = track.active[keep:], track.overlap[keep:]
        part.active_frames = int(sum(part.active))
        part.overlap_frames = int(sum(a and o for a, o in zip(part.active, part.overlap, strict=True)))
        # posterior of the new part: restart from the old mean, weighted as its active frames
        mean = track.posterior()
        part.post_sum = {k: v * part.active_frames for k, v in mean.items()}
        part.post_frames = part.active_frames
        part.last_partial_slot = slot
        self.tracks[track.key] = part
