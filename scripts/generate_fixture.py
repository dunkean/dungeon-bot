#!/usr/bin/env python3
"""Non-biometric tone fixture. Ground truth: synthetic sound, NOT spoken French."""

import json
import math
import pathlib
import struct
import wave

root = pathlib.Path(__file__).resolve().parents[1]
path = root / "fixtures/demo-microphone.wav"
with wave.open(str(path), "wb") as file:
    file.setnchannels(1)
    file.setsampwidth(2)
    file.setframerate(16000)
    for _cycle in range(20):
        samples = [
            int(math.sin(2 * math.pi * 220 * i / 16000) * 6000) if i < 3 * 16000 else 0
            for i in range(4 * 16000)
        ]
        file.writeframes(struct.pack("<" + str(len(samples)) + "h", *samples))
(root / "fixtures/demo-microphone.ground-truth.json").write_text(
    json.dumps(
        {
            "type": "synthetic_tone_not_speech",
            "sample_rate": 16000,
            "frequency_hz": 220,
            "cycles": 20,
            "sound_seconds": 3,
            "silence_seconds": 1,
            "asr_ground_truth": None,
        },
        indent=2,
    )
)
print(path)
