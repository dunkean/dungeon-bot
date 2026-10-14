#!/usr/bin/env python3
"""Run real native ASR on an explicitly synthetic or consented local WAV."""

import argparse
import asyncio
import json
import os
import time
from pathlib import Path

import numpy as np
import soundfile as sf
from dungeonbot_worker.adapters.asr import QwenBackend, VoxtralBackend, WhisperBackend
from dungeonbot_worker.config import WorkerSettings
from scipy.signal import resample_poly

parser = argparse.ArgumentParser()
parser.add_argument("--wav", type=Path, required=True)
source = parser.add_mutually_exclusive_group(required=True)
source.add_argument("--synthetic", action="store_true")
source.add_argument("--consented-recording", action="store_true")
parser.add_argument(
    "--backend", choices=["voxtral_realtime", "qwen3_asr", "faster_whisper"], default="voxtral_realtime"
)
parser.add_argument("--report", type=Path)
args = parser.parse_args()


async def main():
    audio, rate = sf.read(args.wav, dtype="float32", always_2d=True)
    audio = audio.mean(axis=1)
    if len(audio) / rate > 25:
        raise SystemExit("Smoke WAV must be at most 25 seconds")
    if rate != 16000:
        from math import gcd

        divisor = gcd(rate, 16000)
        audio = resample_poly(audio, 16000 // divisor, rate // divisor)
    pcm = np.clip(audio * 32768, -32768, 32767).astype("<i2").tobytes()
    config = WorkerSettings(app_mode="test", asr_backend=args.backend)
    backend = {
        "voxtral_realtime": VoxtralBackend,
        "qwen3_asr": QwenBackend,
        "faster_whisper": WhisperBackend,
    }[args.backend](config)
    began = time.monotonic()
    updates = []

    async def callback(update):
        updates.append((time.monotonic() - began, update))

    stream = await backend.open(callback)
    for offset in range(0, len(pcm), 6400):
        await stream.feed(pcm[offset : offset + 6400])
        await asyncio.sleep(0.2)
    sent_at = time.monotonic()
    if args.backend in {"voxtral_realtime", "qwen3_asr"}:
        await stream.finish(timeout=30)
    else:
        await stream.finish()
    await stream.close()
    final = [entry for entry in updates if entry[1].final]
    partial = [entry for entry in updates if not entry[1].final]
    if not final or not final[-1][1].text.strip():
        raise SystemExit("No non-empty final ASR event — smoke failed")
    report = {
        "source": "synthetic" if args.synthetic else "consented_recording",
        "backend": args.backend,
        "model_id": backend.model_id,
        "audio_seconds": len(audio) / 16000,
        "partial_count": len(partial),
        "first_partial_seconds": partial[0][0] if partial else None,
        "final_after_upload_seconds": time.monotonic() - sent_at,
        "final_text_present": bool(final[-1][1].text.strip()),
        "final_received": True,
    }
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(args.report, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as file:
            json.dump({**report, "final_text": final[-1][1].text}, file, ensure_ascii=False, indent=2)
    print(json.dumps(report, ensure_ascii=False, indent=2))


asyncio.run(main())
