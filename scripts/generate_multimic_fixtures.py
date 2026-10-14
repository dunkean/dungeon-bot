#!/usr/bin/env python3
"""Write reproducible non-speech WAVs and corresponding multi-mic ground truth."""
import argparse
import json
import wave
from pathlib import Path

import numpy as np
from multimic_fixtures import corpus


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("data/multimic-fixtures"))
    args = parser.parse_args()
    for name, observations in corpus().items():
        folder = args.output / name
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        streams = sorted({row["stream_id"] for row in observations})
        length = round(max(row["end_ms"] for row in observations) * 16)
        for stream in streams:
            samples = np.zeros(length, dtype=np.float32)
            for row in observations:
                if row["stream_id"] == stream:
                    start = round(row["start_ms"] * 16)
                    samples[start:start + len(row["audio"])] += row["audio"]
            if name == "audio_hole":
                samples[4800:6400] = 0
            with wave.open(str(folder / f"{stream}.wav"), "wb") as file:
                file.setnchannels(1)
                file.setsampwidth(2)
                file.setframerate(16000)
                file.writeframes(np.clip(samples * 32768, -32768, 32767).astype("<i2").tobytes())
        gold = {"schema_version": 1, "source": "synthetic_non_speech_component_fixture", "inference": False,
                "sample_rate": 16000, "scenario": name, "expected_turns": len({row["turn_id"] for row in observations}),
                "observations": [{key: value for key, value in row.items() if key not in {"audio", "embedding"}} for row in observations],
                "packet_hole": {"stream_id": "mic0", "start_sample": 4800, "end_sample": 6400} if name == "audio_hole" else None}
        (folder / "ground-truth.json").write_text(json.dumps(gold, indent=2), encoding="utf-8")
    print(json.dumps({"scenarios": len(corpus()), "output": str(args.output), "source": "synthetic_non_speech"}))


if __name__ == "__main__":
    main()
