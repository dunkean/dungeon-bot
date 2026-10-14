"""Deterministic component fixtures: synthetic signals/embeddings, NOT speech ML."""
from uuid import NAMESPACE_URL, uuid5

import numpy as np
from dungeonbot_worker.fusion import TurnEvidence


def identifier(name):
    return str(uuid5(NAMESPACE_URL, "dungeonbot-fixture:" + name))


def observation(turn, stream, speaker, start=0, overlap=False, ambiguous=False):
    random = np.random.default_rng(100 + speaker)
    audio = random.normal(0, 0.08, 32000).astype(np.float32)
    vector = np.eye(10, dtype=np.float32)[speaker]
    return {"turn_id": turn, "stream_id": stream, "speaker": speaker, "start_ms": start,
            "end_ms": start + 2000, "overlap": overlap, "ambiguous": ambiguous, "audio": audio, "embedding": vector}


def corpus():
    return {
        "one_voice_two_devices": [observation("a", "mic0", 0), observation("a", "mic1", 0)],
        "two_simultaneous_people": [observation("a", "mic0", 0), observation("b", "mic1", 1)],
        "two_people_one_device": [observation("a", "mic0", 0), observation("b", "mic0", 1, 2100)],
        "moving_third_person": [observation("a", "mic0", 0), observation("b", "mic1", 1), observation("c", "mic0", 2, 2200), observation("c", "mic2", 2, 2200)],
        "ambiguous_identity": [observation("a", "mic0", 0, ambiguous=True)],
        "ten_speakers_six_devices": [observation(f"speaker{i}", f"mic{i % 6}", i, (i // 6) * 2200) for i in range(10)],
        "overlap_same_device": [observation("a", "mic0", 0, overlap=True), observation("b", "mic0", 1, overlap=True)],
        "audio_hole": [observation("a", "mic0", 0)],
    }


def evidence(row, candidate_match):
    stream_id = identifier(row["stream_id"])
    return TurnEvidence(identifier(row["turn_id"] + ":" + row["stream_id"]), stream_id, row["start_ms"], row["end_ms"],
                        "[FIXTURE NON PARLÉE] même texte volontairement", "synthetic-evidence-not-ML", row["audio"].copy(),
                        row["embedding"].copy(), candidate_match, 0.9 if candidate_match else 0,
                        {"snr_estimate": 30, "clipping": 0}, [{"stream_id": stream_id, "source_start_sample": int(row["start_ms"] * 16),
                            "source_end_sample": int(row["end_ms"] * 16), "local_speaker_id": str(row["speaker"]), "is_primary": True}], row["overlap"])
