from dataclasses import dataclass, field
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


def temporal_overlap(a, b):
    intersection = max(0, min(a.end_ms, b.end_ms) - max(a.start_ms, b.start_ms))
    return intersection / max(1, min(a.end_ms - a.start_ms, b.end_ms - b.start_ms))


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
    x = np.convolve(a.audio[start_a:start_a + count].astype(np.float64), kernel, mode="valid")[::8]
    y = np.convolve(b.audio[start_b:start_b + count].astype(np.float64), kernel, mode="valid")[::8]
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


def source_quality(turn):
    # Prefer less noisy/clipped/overlapped sources. Never choose solely by loudness.
    return (
        turn.quality.get("snr_estimate", 0)
        - 100 * turn.quality.get("clipping", 0)
        - 20 * int(turn.overlap)
        + 5 * turn.speaker_confidence
    )


class Fusion:
    def __init__(self, config):
        self.config = config
        self.recent: list[TurnEvidence] = []

    def prune(self):
        self.recent = [
            turn
            for turn in self.recent
            if monotonic() - turn.retained_at < self.config.fusion_finalize_retention_seconds
        ]

    def fuse(self, incoming):
        self.prune()
        # Only a short finalization horizon keeps waveform/embedding material in memory.
        self.recent = [
            turn for turn in self.recent if turn.end_ms >= incoming.start_ms - self.config.fusion_window_ms
        ]
        self.recent = self.recent[-100:]
        for current in self.recent:
            if incoming.stream_id in {source["stream_id"] for source in current.sources}:
                continue
            if current.overlap or incoming.overlap:
                continue
            if current.person_id and incoming.person_id and current.person_id != incoming.person_id:
                continue
            if current.embedding is None or incoming.embedding is None:
                continue
            overlap = temporal_overlap(current, incoming)
            if overlap < self.config.fusion_min_time_overlap:
                continue
            similarity = float(normalize(current.embedding) @ normalize(incoming.embedding))
            if similarity < self.config.fusion_min_cosine:
                continue
            wave_match = correlation(current, incoming)
            if wave_match < self.config.fusion_min_correlation:
                continue
            ids = current.merged_ids + [incoming.utterance_id]
            sources = current.sources + incoming.sources
            chosen = incoming if source_quality(incoming) > source_quality(current) else current
            other = current if chosen is incoming else incoming
            current.text, current.model_id = chosen.text, chosen.model_id
            current.audio, current.embedding = chosen.audio, chosen.embedding
            current.stream_id = chosen.stream_id
            current.start_ms, current.end_ms = chosen.start_ms, chosen.end_ms
            current.person_id = chosen.person_id or other.person_id
            current.speaker_confidence = chosen.speaker_confidence
            current.quality = chosen.quality
            current.diarization = chosen.diarization
            for source in sources:
                source["is_primary"] = source["stream_id"] == chosen.stream_id
                source["duplicate_score"] = min(similarity, wave_match, overlap)
            current.sources, current.merged_ids = sources, ids
            return current, incoming.utterance_id
        self.recent.append(incoming)
        return incoming, None

    def revoke(self, person_id):
        for turn in self.recent:
            if turn.person_id == person_id:
                turn.embedding = None
                turn.person_id = None
