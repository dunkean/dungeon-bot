"""Cheap per-frame signals of the table pipeline: level dBFS, clipping, noise floor, VAD (numpy only).

Frames are 20 ms slots of 320 samples (16 kHz). Nothing here keeps audio: only numbers per frame.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

import numpy as np

SAMPLE_RATE = 16000
SLOT_MS = 20
FRAME = SAMPLE_RATE * SLOT_MS // 1000  # 320 samples
SILENCE_DB = -100.0          # floor of the level scale (digital silence)
DIGITAL_SILENCE_DB = -90.0   # below this a frame is a muted / zero-filled capture, not room noise
INITIAL_NOISE_DB = -65.0     # noise floor used until a phone has enough frames
CLIP_LEVEL = 0.99


def frame_levels(frames: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(n, FRAME) float32 frames -> (level dBFS, clipping fraction) per frame."""
    frames = np.asarray(frames, dtype=np.float32)
    if frames.ndim == 1:
        frames = frames.reshape(1, -1)
    if frames.shape[1] == 0:
        return np.full(len(frames), SILENCE_DB), np.zeros(len(frames))
    power = np.mean(np.square(frames, dtype=np.float64), axis=1)
    levels = np.maximum(10.0 * np.log10(power + 1e-12), SILENCE_DB)
    clipping = np.mean(np.abs(frames) >= CLIP_LEVEL, axis=1)
    return levels, clipping


def db_to_power(db: np.ndarray | float) -> np.ndarray:
    return np.power(10.0, np.asarray(db, dtype=np.float64) / 10.0)


class NoiseFloor:
    """Low percentile of the frame levels over a sliding window (seconds), refreshed every `refresh` frames."""

    def __init__(self, window_s: float, *, percentile: float = 10.0, refresh: int = 25):
        self.percentile, self.refresh = percentile, refresh
        self._size = max(50, int(window_s * 1000 / SLOT_MS))
        self._buffer = np.full(self._size, np.nan, dtype=np.float32)
        self._index = 0
        self._count = 0
        self._since = 0
        self.value = INITIAL_NOISE_DB
        self.ready = False

    def resize(self, window_s: float) -> None:
        size = max(50, int(window_s * 1000 / SLOT_MS))
        if size == self._size:
            return
        recent = self._recent()
        self._size = size
        self._buffer = np.full(size, np.nan, dtype=np.float32)
        recent = recent[-size:]
        self._buffer[: len(recent)] = recent
        self._index = len(recent) % size
        self._count = len(recent)
        self._since = self.refresh  # recompute on the next push

    def _recent(self) -> np.ndarray:
        if self._count < self._size:
            return self._buffer[: self._count].copy()
        return np.concatenate((self._buffer[self._index:], self._buffer[: self._index]))

    def push(self, level_db: float) -> float:
        if level_db > DIGITAL_SILENCE_DB:  # zero-filled frames would drag the floor to -100 dB
            self._buffer[self._index] = level_db
            self._index = (self._index + 1) % self._size
            self._count = min(self._count + 1, self._size)
            self._since += 1
            if self._since >= self.refresh or (not self.ready and self._count >= 10):
                self._since = 0
                filled = self._buffer[: self._count] if self._count < self._size else self._buffer
                self.value = float(np.percentile(filled, self.percentile))
                self.ready = self._count >= 50
        return self.value

    def reset(self) -> None:
        self._buffer[:] = np.nan
        self._index = self._count = self._since = 0
        self.value, self.ready = INITIAL_NOISE_DB, False


class FrameVAD:
    """Speech probability per 20 ms frame.

    mode "silero": a stateful stream from vad_factory() (adapters.voice.SileroStream buffers 512-sample
    windows internally and returns the last probability, i.e. one ONNX call per 32 ms); "energy": soft
    threshold of the level above the noise floor. A failing Silero stream degrades to energy.
    """

    def __init__(self, mode: str, factory: Callable[[], Any] | None):
        self.factory = factory
        self.stream: Any = None
        self.mode = "energy"
        self.errors = 0
        self.set_mode(mode)

    def set_mode(self, mode: str) -> None:
        if mode == "silero" and self.factory is not None:
            if self.stream is None:
                try:
                    self.stream = self.factory()
                except Exception:
                    self.errors += 1
                    self.stream = None
            self.mode = "silero" if self.stream is not None else "energy"
        else:
            self.mode = "energy"
            self.stream = None

    def reset(self) -> None:
        """Discontinuity (gap, unmute): forget the recurrent state of the Silero stream."""
        if self.stream is None:
            return
        model = getattr(self.stream, "model", None)
        reset = getattr(model, "reset_states", None)
        try:
            if callable(reset):
                reset()
            if hasattr(self.stream, "pending"):
                self.stream.pending = np.empty(0, dtype=np.float32)
            if hasattr(self.stream, "last"):
                self.stream.last = 0.0
        except Exception:
            self.errors += 1

    @staticmethod
    def energy(level_db: float, noise_db: float, threshold_db: float) -> float:
        # 0 at threshold - 3 dB, 1 at threshold + 3 dB.
        return float(np.clip((level_db - noise_db - threshold_db + 3.0) / 6.0, 0.0, 1.0))

    def probability(self, frame: np.ndarray, level_db: float, noise_db: float, energy_db: float) -> float:
        if self.mode == "silero" and self.stream is not None:
            try:
                return float(self.stream.probability(np.asarray(frame, dtype=np.float32)))
            except Exception:
                self.errors += 1
                self.stream, self.mode = None, "energy"
        return self.energy(level_db, noise_db, energy_db)
