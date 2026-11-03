"""Durable session archive of the table pipeline (files only, no model)."""
import asyncio
import json
import wave

import numpy as np
from dungeonbot_worker.table.archive import SessionArchive


def test_archive_writes_audio_events_decisions_and_transcript(tmp_path):
    arch = SessionArchive(tmp_path, "sess/1", audio=True)
    pcm = (np.arange(320, dtype=np.int16) * 10).astype("<i2").tobytes()
    for k in range(10):
        arch.audio("phone-a", k * 320, k * 20.0, pcm)
    arch.gap("phone-a")
    arch.audio("phone-a", 50 * 320, 1000.0, pcm)        # discontinuity -> new anchor
    arch.event("utterance.partial", "u1", {"text": "bon"})  # partials skipped by default
    arch.event("utterance.final", "u1", {"start_ms": 0, "end_ms": 900, "text": "bonjour à tous",
                                         "person_id": "p1", "metadata": {"attribution": "presence"}})
    arch.event("utterance.classification", "u1", {"category": "OUT_OF_GAME", "confidence": 0.9,
                                                  "metadata": {"curation": {"text": "Bonjour à tous."}}})
    arch.decision({"kind": "identity", "utterance_id": "u1", "decision": {"person_id": "p1"}})
    arch.update_meta(phones={"phone-a": {"owner": "p1"}})
    arch.close(erase=False, summary={"counters": {"utterances": 1}})

    d = arch.dir
    with wave.open(str(d / "audio" / "phone-a.wav")) as w:
        assert w.getframerate() == 16000 and w.getnframes() == 11 * 320
    anchors = [json.loads(line) for line in (d / "audio" / "phone-a.idx.jsonl").read_text().splitlines()]
    assert [a["file_sample"] for a in anchors] == [0, 3200] and anchors[1]["sample_index"] == 16000
    events = [json.loads(line) for line in (d / "events.jsonl").read_text().splitlines()]
    assert [e["type"] for e in events] == ["utterance.final", "utterance.classification"]
    rows = json.loads((d / "transcript.json").read_text())["utterances"]
    assert rows[0]["raw_text"] == "bonjour à tous" and rows[0]["curated_text"] == "Bonjour à tous."
    assert rows[0]["category"] == "OUT_OF_GAME" and rows[0]["person_id"] == "p1"
    meta = json.loads((d / "meta.json").read_text())
    assert meta["audio_files"]["phone-a"]["samples"] == 11 * 320 and meta["summary"]["counters"]["utterances"] == 1
    assert "/" not in d.name.split("_", 2)[-1]


def test_archive_erase_removes_everything(tmp_path):
    arch = SessionArchive(tmp_path, "s2", audio=True)
    arch.audio("p", 0, 0.0, b"\0\0" * 320)
    arch.close(erase=True)
    assert not arch.dir.exists()
    arch2 = SessionArchive(tmp_path, "s3", audio=False)
    arch2.audio("p", 0, 0.0, b"\0\0" * 320)
    arch2.close(erase=False)
    assert not (arch2.dir / "audio" / "p.wav").exists() and (arch2.dir / "transcript.json").exists()
    arch2.close(erase=True)          # erase after a normal close still deletes
    assert not arch2.dir.exists()


def test_archive_never_raises_after_close(tmp_path):
    arch = SessionArchive(tmp_path, "s4")
    arch.close(erase=False)
    arch.audio("p", 0, 0.0, b"\0\0")
    arch.event("utterance.final", "u", {"text": "x"})
    arch.decision({"kind": "x"})
    arch.flush()
    asyncio.run(asyncio.sleep(0))
