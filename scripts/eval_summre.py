#!/usr/bin/env python3
"""Real-model evaluation on French multi-speaker meetings (SUMM-RE, CC BY-SA 4.0).

For each meeting (one far-field mix of 3-4 speakers + reference RTTM):
  1. Diarization: streams the whole mix through Nemotron-3 (same streaming path as the
     worker) and reports a frame-level DER (no collar, overlaps scored) with optimal mapping.
  2. Voiceprint: enrolls every speaker with the worker's real `enroll()` on their first
     ~35 s of solo speech, then identifies later solo turns (3-10 s) against all enrolled
     speakers with the worker's `match_speaker` thresholds -> correct / unknown / wrong.
Both are run on the clean mix and on a "phone" degradation (300-3400 Hz band, 8 kHz
resampling, compression, room noise, gain jitter) to mimic a phone lying on the table.

Usage (GPU worker venv, from the repo root):
  services/gpu-worker/.venv/bin/python scripts/eval_summre.py ~/dbeval/summre --meetings 007a_ECRH
Download: scripts/eval_summre.py --download ~/dbeval/summre (3 meetings, ~120 MB).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import urllib.request
import wave
from collections import defaultdict
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
for extra in ("services/gpu-worker", "packages/contracts"):
    sys.path.insert(0, str(ROOT / extra))

DATASET = "https://huggingface.co/datasets/ggfox00000/dia-summre-test/resolve/main"
DEFAULT_MEETINGS = ["007a_ECRH", "012c_EBPZ", "013c_EAPD"]


def download(target: Path, meetings):
    target.mkdir(parents=True, exist_ok=True)
    for meeting in meetings:
        for url, name in ((f"{DATASET}/summre-B/audio/{meeting}.wav", f"B_{meeting}.wav"),
                          (f"{DATASET}/summre-B/rttm/{meeting}.rttm", f"{meeting}.rttm")):
            if not (target / name).exists():
                print("download", name, flush=True)
                urllib.request.urlretrieve(url, target / name)


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as file:
        assert file.getframerate() == 16000 and file.getsampwidth() == 2, path
        data = np.frombuffer(file.readframes(file.getnframes()), dtype="<i2").astype(np.float32) / 32768
        if file.getnchannels() > 1:
            data = data.reshape(-1, file.getnchannels()).mean(axis=1)
    return data


def read_rttm(path: Path):
    turns = []
    for line in path.read_text().splitlines():
        parts = line.split()
        if parts and parts[0] == "SPEAKER":
            start, duration = float(parts[3]), float(parts[4])
            turns.append((start, start + duration, parts[7]))
    return sorted(turns)


def to_pcm(audio: np.ndarray) -> bytes:
    return (np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes()


def phone(audio: np.ndarray, seed=0) -> np.ndarray:
    """Cheap phone-on-the-table simulation: narrow band, 8 kHz, AGC-ish compression, noise."""
    rng = np.random.default_rng(seed)
    spectrum = np.fft.rfft(audio)
    freqs = np.fft.rfftfreq(len(audio), 1 / 16000)
    spectrum[(freqs < 300) | (freqs > 3400)] *= 0.05
    narrow = np.fft.irfft(spectrum, len(audio))
    # 8 kHz round trip (aliasing-free since already band-limited).
    narrow = np.interp(np.arange(len(audio)), np.arange(0, len(audio), 2), narrow[::2])
    # Soft compression + slow gain jitter (phone AGC / distance changes).
    gain = 1 + 0.3 * np.sin(2 * np.pi * np.arange(len(audio)) / (16000 * 7.3))
    narrow = np.tanh(3 * narrow * gain) / 3
    narrow /= max(1e-6, np.percentile(np.abs(narrow), 99.5)) / 0.5
    # Room noise ~20 dB below speech level.
    noise = rng.normal(0, 1, len(audio)).astype(np.float32)
    noise = np.convolve(noise, np.ones(8) / 8, mode="same")
    speech_rms = np.sqrt(np.mean(narrow ** 2))
    narrow = narrow + noise * speech_rms / 10 / max(1e-6, np.sqrt(np.mean(noise ** 2)))
    return narrow.astype(np.float32)


def solo_segments(turns, min_len):
    """Turns that overlap no other speaker, trimmed 0.1 s each side."""
    result = []
    for start, end, speaker in turns:
        overlapped = any(s < end and e > start and spk != speaker for s, e, spk in turns)
        if not overlapped and end - start >= min_len + 0.2:
            result.append((start + 0.1, end - 0.1, speaker))
    return result


def der(turns, chunks, duration, threshold):
    frames = int(duration * 100)
    speakers = sorted({t[2] for t in turns})
    reference = np.zeros((frames, len(speakers)), dtype=bool)
    for start, end, speaker in turns:
        reference[int(start * 100):int(end * 100), speakers.index(speaker)] = True
    probabilities = np.concatenate([chunk.probabilities for chunk in chunks])[:frames]
    hypothesis = np.zeros((frames, probabilities.shape[1]), dtype=bool)
    hypothesis[:len(probabilities)] = probabilities >= threshold
    used = [k for k in range(hypothesis.shape[1]) if hypothesis[:, k].sum() > 50]
    overlap = reference.T.astype(np.int64) @ hypothesis.astype(np.int64)  # ref x hyp co-activity frames
    from scipy.optimize import linear_sum_assignment

    rows, cols = linear_sum_assignment(-overlap)
    best = (int(overlap[rows, cols].sum()), None)
    ref_count, hyp_count = reference.sum(1), hypothesis.sum(1)
    total = int(ref_count.sum())
    miss = int(np.maximum(0, ref_count - hyp_count).sum())
    false_alarm = int(np.maximum(0, hyp_count - ref_count).sum())
    confusion = int(np.minimum(ref_count, hyp_count).sum()) - best[0]
    return {"der": round((miss + false_alarm + confusion) / total, 4), "miss": round(miss / total, 4),
            "false_alarm": round(false_alarm / total, 4), "confusion": round(confusion / total, 4),
            "reference_speakers": len(speakers), "hypothesis_speakers": len(used)}


async def evaluate(engine, config, audio, turns, label, enroll_audio=None):
    enroll_audio = audio if enroll_audio is None else enroll_audio
    from dungeonbot_worker.adapters.voice import match_speaker, normalize
    from dungeonbot_worker.pipeline import enroll

    report = {"variant": label}
    # 1) Streaming diarization over the whole meeting (0.5 s packets like the phones).
    started = time.perf_counter()
    stream = engine.diar.open()
    pcm = to_pcm(audio)
    chunks = []
    step = 16000  # 0.5 s of PCM16
    for offset in range(0, len(pcm), step):
        chunks += await asyncio.to_thread(stream.feed, pcm[offset:offset + step], offset + step >= len(pcm))
    elapsed = time.perf_counter() - started
    report["diarization"] = {**der(turns, chunks, len(audio) / 16000, config.diar_activity_threshold),
                             "rtf": round(elapsed / (len(audio) / 16000), 4)}
    # 2) Enrollment on the first ~35 s of each speaker's solo speech.
    solos = solo_segments(turns, 1.0)
    by_speaker = defaultdict(list)
    for segment in solos:
        by_speaker[segment[2]].append(segment)
    candidates, enrolled_until, enrollment = [], {}, {}
    for speaker, segments in sorted(by_speaker.items()):
        takes, seconds = [], 0.0
        for start, end, _ in segments:
            if seconds >= 35 or len(takes) >= 6:
                break
            piece = enroll_audio[int(start * 16000):int(min(end, start + 20) * 16000)]
            takes.append(piece)
            seconds += len(piece) / 16000
            enrolled_until[speaker] = end
        joined = np.concatenate([np.concatenate((take, np.zeros(1600, np.float32))) for take in takes])[:60 * 16000]
        result = await enroll(engine, to_pcm(joined))
        enrollment[speaker] = {"accepted": result["accepted"], "speech_s": round(result["speech_seconds"], 1),
                               "snr": round(result["quality"].get("snr_estimate", 0), 1),
                               **({"mixed": True} if result["quality"].get("mixed_speech") else {}),
                               **({"dispersion": round(result["quality"]["embedding_dispersion"], 3)}
                                  if result["accepted"] else {})}
        if result["accepted"]:
            candidates.append({"person_id": speaker, "model_id": result["model_id"], "embeddings": result["embeddings"]})
    report["enrollment"] = enrollment
    # 3) Identification of later solo turns (3-10 s), like the live pipeline's per-turn embedding.
    outcome = defaultdict(lambda: defaultdict(int))
    scores = []
    for start, end, speaker in solos:
        if speaker not in enrolled_until or start < enrolled_until[speaker] + 1 or end - start < 3:
            continue
        piece = audio[int(start * 16000):int(min(end, start + 10) * 16000)]
        vector = await asyncio.to_thread(engine.embedding.extract, piece)
        person, score, margin = match_speaker(vector, candidates, config.speaker_min_cosine, config.speaker_min_margin)
        status = "correct" if person == speaker else "unknown" if person is None else "wrong"
        outcome[speaker][status] += 1
        own = next((c for c in candidates if c["person_id"] == speaker), None)
        if own:
            own_score = float(np.mean(sorted(float(normalize(vector) @ normalize(ref)) for ref in own["embeddings"])[-2:]))
            scores.append(own_score)
    totals = defaultdict(int)
    for counts in outcome.values():
        for key, value in counts.items():
            totals[key] += value
    n = sum(totals.values()) or 1
    report["identification"] = {"turns": sum(totals.values()),
                                **{key: round(totals[key] / n, 3) for key in ("correct", "unknown", "wrong")},
                                "own_score_p10_p50": [round(float(np.percentile(scores, 10)), 3),
                                                      round(float(np.percentile(scores, 50)), 3)] if scores else None,
                                "per_speaker": {k: dict(v) for k, v in outcome.items()}}
    return report


def build_engine():
    from types import SimpleNamespace

    from dungeonbot_worker.config import WorkerSettings
    from dungeonbot_worker.main import load_adapters

    config = WorkerSettings(app_mode="test", asr_backend="mock", diar_backend="nemotron3",
                            embedding_backend="wespeaker_onnx", embedding_onnx_path=str(ROOT / "models/ecapa.onnx"),
                            embedding_sha256="d71b85d9b48058ef68004f04f1b78acebefb9dfcf542e19b976a12a5ad1f10b0",
                            llm_provider="disabled")
    _, diar, embedding, vad_factory = load_adapters(config)
    return SimpleNamespace(config=config, diar=diar, embedding=embedding, vad_factory=vad_factory), config


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--meetings", nargs="*", default=DEFAULT_MEETINGS)
    parser.add_argument("--minutes", type=float, default=0, help="truncate each meeting (0 = full)")
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--variants", nargs="*", default=["clean", "phone", "enroll_clean_identify_phone"])
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.download:
        download(args.directory, args.meetings)
    engine, config = build_engine()
    reports = []
    for meeting in args.meetings:
        audio = read_wav(args.directory / f"B_{meeting}.wav")
        turns = read_rttm(args.directory / f"{meeting}.rttm")
        if args.minutes:
            limit = args.minutes * 60
            audio = audio[:int(limit * 16000)]
            turns = [(s, min(e, limit), k) for s, e, k in turns if s < limit]
        for variant in args.variants:
            signal = audio if variant == "clean" else phone(audio)
            report = {"meeting": meeting, "minutes": round(len(audio) / 16000 / 60, 1),
                      **await evaluate(engine, config, signal, turns, variant,
                                       enroll_audio=audio if variant == "enroll_clean_identify_phone" else None)}
            print(json.dumps(report, ensure_ascii=False), flush=True)
            reports.append(report)
    if args.output:
        args.output.write_text(json.dumps(reports, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
