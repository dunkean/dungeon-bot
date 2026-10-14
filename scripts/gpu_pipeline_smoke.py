#!/usr/bin/env python3
"""Exercise real VAD/diarization/embedding/ASR models, validating every emitted event.

Uses an in-memory event sink to isolate inference. Does not claim VM persistence,
real telephone capture, speaker-ID accuracy or multi-microphone capacity.
"""

import argparse
import asyncio
import json
import time
from collections import Counter
from pathlib import Path
from uuid import uuid4

import numpy as np
import soundfile as sf
from dungeonbot_contracts import WorkerEvent
from dungeonbot_contracts.audio import AudioPacket
from dungeonbot_worker.classification import Classifier
from dungeonbot_worker.config import WorkerSettings
from dungeonbot_worker.main import load_adapters
from dungeonbot_worker.pipeline import SessionPipeline
from scipy.signal import resample_poly

parser = argparse.ArgumentParser()
parser.add_argument("--wav", type=Path, required=True)
parser.add_argument("--disable-llm", action="store_true")
source = parser.add_mutually_exclusive_group(required=True)
source.add_argument("--synthetic", action="store_true")
source.add_argument("--consented-recording", action="store_true")
args = parser.parse_args()


class ValidatingMemorySink:
    def __init__(self):
        self.events = []

    async def publish(self, event):
        self.events.append(WorkerEvent.model_validate(event))

    async def drain(self, timeout=8):
        pass


async def main():
    config = WorkerSettings(app_mode="test")
    if "mock" in {config.asr_backend, config.diar_backend, config.embedding_backend}:
        raise SystemExit("Configure real backends in .env.gpu. This smoke refuses all mock adapters.")
    if args.disable_llm:
        config.llm_provider = "disabled"
    audio, rate = sf.read(args.wav, dtype="float32", always_2d=True)
    audio = audio.mean(axis=1)
    if not 0 < len(audio) / rate <= 25:
        raise SystemExit("WAV must contain between 0 and 25 seconds")
    if rate != 16000:
        from math import gcd

        divisor = gcd(rate, 16000)
        audio = resample_poly(audio, 16000 // divisor, rate // divisor)
    # Trailing silence flushes VAD, while stream.finish also flushes diar lookahead.
    audio = np.concatenate((audio, np.zeros(16000, dtype=np.float32)))
    pcm = np.clip(audio * 32768, -32768, 32767).astype("<i2")
    asr, diar, embedding, vad_factory = await asyncio.to_thread(load_adapters, config)
    await asr.warmup()
    sink = ValidatingMemorySink()
    engine = SessionPipeline(config, asr, diar, embedding, vad_factory, Classifier(config), sink)
    stream = await engine.open(
        {
            "stream_id": str(uuid4()),
            "session_id": str(uuid4()),
            "anchor_ms": 0,
            "anchor_sample": 0,
            "alignment_uncertainty_ms": 5,
            "candidates": [],
        }
    )
    began = time.monotonic()
    try:
        for offset in range(0, len(pcm) - 319, 320):
            await stream.feed(
                AudioPacket(offset // 320, offset, pcm[offset : offset + 320].tobytes()).encode()
            )
            await asyncio.sleep(0.02)
        await stream.finish()
        await asyncio.gather(*engine.tasks)
        finals = [event for event in sink.events if event.event_type == "utterance.final" and event.text]
        if not finals:
            raise SystemExit("No real final speech transcript: smoke failed")
        print(
            json.dumps(
                {
                    "source": "synthetic" if args.synthetic else "consented_recording",
                    "event_sink": "memory_not_VM",
                    "models": {"asr": asr.model_id, "diar": diar.model_id, "embedding": embedding.model_id},
                    "events": dict(Counter(event.event_type for event in sink.events)),
                    "final_utterances": len(finals),
                    "all_unknown_without_candidates": all(event.person_id is None for event in finals),
                    "elapsed_seconds": time.monotonic() - began,
                    "llm_disabled": config.llm_provider == "disabled",
                },
                indent=2,
            )
        )
    finally:
        await engine.classifier.close()


asyncio.run(main())
