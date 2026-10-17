"""Combine explicitly synthetic Windows SAPI voices into one two-speaker PCM fixture."""
import argparse
import json
import subprocess
import tempfile
import wave
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, default=Path("data/dungeonbot-dd5-demo"))
    parser.add_argument("--output", type=Path, default=Path("data/dd5-demo/synthetic-two-speakers.wav"))
    args = parser.parse_args()
    pcm = bytearray(b"\0" * 16000 * 2 * 4)
    turns = []
    with tempfile.TemporaryDirectory() as temp:
        for number, name in enumerate(("speaker-fr.wav", "speaker-en.wav")):
            target = Path(temp) / name
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(args.input / name), "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(target)], check=True)
            with wave.open(str(target)) as file:
                speech = file.readframes(file.getnframes())
            start_ms = len(pcm) / 32
            pcm.extend(speech)
            turns.append({"speaker": number, "start_ms": start_ms, "end_ms": len(pcm) / 32})
            pcm.extend(b"\0" * 16000 * 2 * 3)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(args.output), "wb") as file:
        file.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        file.writeframes(pcm)
    args.output.with_suffix(".json").write_text(json.dumps({"source": "synthetic_windows_sapi", "human_recording": False,
        "voices": ["Microsoft Hortense Desktop", "Microsoft Zira Desktop"], "turns": turns}, indent=2))
    print(json.dumps({"wav": str(args.output), "seconds": len(pcm) / 32000, "source": "synthetic_windows_sapi"}))


if __name__ == "__main__":
    main()
