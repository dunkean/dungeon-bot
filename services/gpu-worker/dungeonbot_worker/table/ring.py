"""Per-phone ring buffer on the common session timeline (RAM only, bounded, never written to disk).

The session timeline is cut in 20 ms slots: slot k covers timeline samples [k*320, (k+1)*320) where a
timeline sample is round(session_ms * 16). Each phone writes its PCM at the slot positions derived from
the session_ms of its packets, so every phone's slot k is the same instant. Per slot the ring keeps the
audio (int16), the frame metrics computed at ingest (level, SNR, VAD, clipping), the phone's own sample
index at the slot start (for Source sample ranges) and the wall-clock arrival time (latency metrics).
"""
from __future__ import annotations

import numpy as np

from .levels import FRAME, SAMPLE_RATE, SLOT_MS

SAMPLES_PER_MS = SAMPLE_RATE // 1000      # 16
RESYNC_SAMPLES = FRAME // 2               # 10 ms: closer to the expected position = contiguous audio
MAX_FILL_SAMPLES = 2 * FRAME              # 40 ms: small holes are zero filled, larger ones are gaps


class PhoneRing:
    def __init__(self, seconds: float):
        self.capacity = max(50, int(seconds * 1000 / SLOT_MS))
        self._allocate(self.capacity)
        self.cursor: int | None = None    # next expected timeline sample
        self.first_slot: int | None = None
        self.reached: int | None = None   # first slot not complete yet (everything before is final)
        self.discontinuities = 0
        self.dropped_samples = 0

    def _allocate(self, capacity: int) -> None:
        self.audio = np.zeros((capacity, FRAME), dtype=np.int16)
        self.slot_ids = np.full(capacity, -1, dtype=np.int64)
        self.complete = np.zeros(capacity, dtype=bool)
        self.level = np.full(capacity, np.nan, dtype=np.float32)
        self.snr = np.full(capacity, np.nan, dtype=np.float32)
        self.vad = np.zeros(capacity, dtype=np.float32)
        self.clip = np.zeros(capacity, dtype=np.float32)
        self.sample0 = np.zeros(capacity, dtype=np.int64)
        self.arrival = np.zeros(capacity, dtype=np.float64)

    # -- writing -------------------------------------------------------------------------------------

    def _init_row(self, slot: int, offset: int, now: float) -> int:
        idx = slot % self.capacity
        self.slot_ids[idx] = slot
        self.complete[idx] = False
        self.audio[idx] = 0
        self.level[idx] = np.nan
        self.snr[idx] = np.nan
        self.vad[idx] = 0.0
        self.clip[idx] = 0.0
        self.sample0[idx] = slot * FRAME + offset
        self.arrival[idx] = now
        return idx

    def _close_partial(self) -> list[int]:
        """Finish the slot under the cursor at a discontinuity: kept (zero tail) if at least half filled."""
        if self.cursor is None or self.cursor % FRAME == 0:
            return []
        slot, fill = divmod(self.cursor, FRAME)
        idx = slot % self.capacity
        if self.slot_ids[idx] != slot:
            return []
        if fill >= FRAME // 2:
            self.complete[idx] = True
            self.reached = slot + 1
            return [slot]
        self.slot_ids[idx] = -1
        return []

    def mark_gap(self) -> list[int]:
        """Packet loss / clock discontinuity: the next packet re-anchors on its own session_ms."""
        done = self._close_partial()
        if self.cursor is not None:
            self.discontinuities += 1
        self.cursor = None
        return done

    def write(self, sample_index: int, session_ms: float, samples: np.ndarray, now: float) -> list[int]:
        """Write PCM16 samples; returns the slots completed by this write (in order).

        Positions come from session_ms (the phone's sample index mapped on the session clock). Clock
        drift and re-anchoring move them slightly against the samples already written: up to
        RESYNC_SAMPLES the audio stays contiguous, small forward jumps (<= MAX_FILL_SAMPLES) are zero
        filled, small backward jumps drop the replayed samples, larger jumps are discontinuities.
        """
        samples = np.asarray(samples, dtype=np.int16).reshape(-1)
        pos = int(round(float(session_ms) * SAMPLES_PER_MS))
        if pos < 0:
            samples, sample_index, pos = samples[-pos:], sample_index - pos, 0
        completed: list[int] = []
        if self.cursor is not None:
            delta = pos - self.cursor
            if abs(delta) <= RESYNC_SAMPLES:
                pos = self.cursor                   # same samples, placed contiguously
            elif 0 < delta <= MAX_FILL_SAMPLES:
                samples = np.concatenate((np.zeros(delta, dtype=np.int16), samples))
                sample_index -= delta
                pos = self.cursor
            elif delta > 0:
                completed += self._close_partial()
                self.discontinuities += 1
                self.cursor = None
            # delta < -RESYNC_SAMPLES: handled below (the replayed part is dropped)
        if self.cursor is None and self.reached is not None and pos < self.reached * FRAME:
            skip = self.reached * FRAME - pos       # never rewrite slots already final
            self.dropped_samples += min(skip, len(samples))
            samples, sample_index, pos = samples[skip:], sample_index + skip, pos + skip
        elif self.cursor is not None and pos < self.cursor:
            skip = self.cursor - pos                # timeline went backwards: drop the replayed part
            self.dropped_samples += min(skip, len(samples))
            samples, sample_index, pos = samples[skip:], sample_index + skip, self.cursor
        n = len(samples)
        if n == 0:
            return completed
        offset = int(sample_index) - pos            # phone sample index = timeline sample + offset
        if self.cursor is None:
            self.cursor = pos
            if self.first_slot is None:
                self.first_slot = pos // FRAME
            if self.reached is None or pos // FRAME > self.reached:
                self.reached = pos // FRAME
        i = 0
        while i < n:
            slot, off = divmod(self.cursor, FRAME)
            idx = slot % self.capacity
            if self.slot_ids[idx] != slot:
                idx = self._init_row(slot, offset, now)
            take = min(FRAME - off, n - i)
            self.audio[idx, off:off + take] = samples[i:i + take]
            i += take
            self.cursor += take
            if off + take == FRAME:
                self.complete[idx] = True
                self.arrival[idx] = now
                self.reached = slot + 1
                completed.append(slot)
        return completed

    def set_metrics(self, slot: int, level: float, snr: float, vad: float, clip: float) -> None:
        idx = slot % self.capacity
        if self.slot_ids[idx] == slot:
            self.level[idx], self.snr[idx], self.vad[idx], self.clip[idx] = level, snr, vad, clip

    # -- reading -------------------------------------------------------------------------------------

    def _valid(self, slot_a: int, slot_b: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        slots = np.arange(slot_a, max(slot_a, slot_b), dtype=np.int64)
        idx = slots % self.capacity
        ok = (self.slot_ids[idx] == slots) & self.complete[idx] & np.isfinite(self.level[idx])
        return slots, idx, ok

    def has(self, slot: int) -> bool:
        idx = slot % self.capacity
        return bool(self.slot_ids[idx] == slot and self.complete[idx] and np.isfinite(self.level[idx]))

    def frame(self, slot: int) -> np.ndarray | None:
        """Raw int16 audio of one complete slot (view)."""
        idx = slot % self.capacity
        if self.slot_ids[idx] != slot:
            return None
        return self.audio[idx]

    def metrics(self, slot_a: int, slot_b: int) -> tuple[np.ndarray, ...]:
        """(ok, level_db, snr_db, vad, clip) arrays for slots [slot_a, slot_b); NaN / 0 where missing."""
        _, idx, ok = self._valid(slot_a, slot_b)
        level = np.where(ok, self.level[idx], np.nan)
        snr = np.where(ok, self.snr[idx], np.nan)
        vad = np.where(ok, self.vad[idx], 0.0)
        clip = np.where(ok, self.clip[idx], 0.0)
        return ok, level, snr, vad, clip

    def read(self, slot_a: int, slot_b: int) -> np.ndarray:
        """float32 audio of [slot_a, slot_b) with zeros for missing / overwritten slots (always a copy)."""
        slots, idx, ok = self._valid(slot_a, slot_b)
        out = np.zeros((len(slots), FRAME), dtype=np.float32)
        if ok.any():
            out[ok] = self.audio[idx[ok]].astype(np.float32) / 32768.0
        return out.reshape(-1)

    def sample_range(self, slot_a: int, slot_b: int) -> tuple[int, int]:
        """Phone sample index range covering [slot_a, slot_b) (extrapolated from the valid slots)."""
        slots, idx, ok = self._valid(slot_a, slot_b)
        if not ok.any():
            return 0, 0
        first, last = int(slots[ok][0]), int(slots[ok][-1])
        start = int(self.sample0[first % self.capacity]) - (first - slot_a) * FRAME
        end = int(self.sample0[last % self.capacity]) + (slot_b - last) * FRAME
        start = max(0, start)
        return start, max(start, end)

    def arrival_of(self, slot: int) -> float | None:
        idx = slot % self.capacity
        if self.slot_ids[idx] != slot or not self.complete[idx]:
            return None
        return float(self.arrival[idx])

    # -- maintenance ---------------------------------------------------------------------------------

    def resize(self, seconds: float) -> None:
        capacity = max(50, int(seconds * 1000 / SLOT_MS))
        if capacity == self.capacity:
            return
        old = (self.audio, self.slot_ids, self.complete, self.level, self.snr, self.vad, self.clip,
               self.sample0, self.arrival, self.capacity)
        self._allocate(capacity)
        self.capacity = capacity
        audio, slot_ids, complete, level, snr, vad, clip, sample0, arrival, _ = old
        keep = slot_ids >= 0
        if self.reached is not None:
            keep &= slot_ids >= self.reached + 1 - capacity
        for src in np.flatnonzero(keep):
            slot = int(slot_ids[src])
            dst = slot % capacity
            self.audio[dst], self.slot_ids[dst], self.complete[dst] = audio[src], slot, complete[src]
            self.level[dst], self.snr[dst], self.vad[dst], self.clip[dst] = level[src], snr[src], vad[src], clip[src]
            self.sample0[dst], self.arrival[dst] = sample0[src], arrival[src]

    def clear(self) -> None:
        """Erase: zero the audio and forget every slot."""
        self.audio[:] = 0
        self.slot_ids[:] = -1
        self.complete[:] = False
        self.level[:] = np.nan
        self.snr[:] = np.nan
        self.cursor = self.first_slot = self.reached = None
