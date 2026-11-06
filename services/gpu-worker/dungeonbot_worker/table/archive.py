"""Durable session archive of the table pipeline (local PC only, for later analysis / a final pass).

One directory per table session: <root>/<UTC start>_<session_id>/
  meta.json            session, phones/owners, roster, tuning, start/end, counters (rewritten on close)
  audio/<stream>.wav   16 kHz mono PCM16 per phone, as received (header patched on flush/close)
  audio/<stream>.idx.jsonl   timeline anchors: {"file_sample", "sample_index", "session_ms"} at start and
                       after every discontinuity (gap, mute, reconnection), so files can be re-aligned
  events.jsonl         every emitted event (utterance.final / classification / speaker.*), with the full
                       metadata: raw text, phone alternatives, speaker candidates, curation result, timing
  decisions.jsonl      identity decisions (presence frame posterior, utterance profile, voiceprint scores,
                       final choice), calibration results, tuning changes, periodic presence snapshots
  transcript.json      on close: one row per utterance with raw text, curated text, speaker, category,
                       confidences (built from events.jsonl)

Size: audio ~115 MB per phone-hour (7 phones ~0.8 GB/h); the JSON files are a few MB per session.
Erasing the session (privacy erase) deletes the whole directory, closed or not (erase_archives). A network
loss between this PC and the site erases nothing here. No embeddings are ever written.
"""
from __future__ import annotations

import contextlib
import json
import re
import shutil
import struct
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

SAMPLE_RATE = 16000
FLUSH_BYTES = 64 * 1024          # per phone buffer before a write (~2 s)
SAFE = re.compile(r"[^A-Za-z0-9_.-]+")


def _safe(name: str) -> str:
    return SAFE.sub("_", str(name))[:80] or "x"


def _json_default(value: Any) -> Any:
    if isinstance(value, np.floating):
        return float(value)
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, set | tuple):
        return list(value)
    return str(value)


def _dumps(record: dict) -> str:
    return json.dumps(record, ensure_ascii=False, default=_json_default, separators=(",", ":"))


def _wav_header(data_bytes: int) -> bytes:
    return (b"RIFF" + struct.pack("<I", 36 + data_bytes) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, 1, SAMPLE_RATE, SAMPLE_RATE * 2, 2, 16) +
            b"data" + struct.pack("<I", data_bytes))


class _PhoneAudio:
    def __init__(self, directory: Path, stream_id: str):
        self.path = directory / f"{_safe(stream_id)}.wav"
        self.idx_path = directory / f"{_safe(stream_id)}.idx.jsonl"
        self.file = open(self.path, "wb")  # noqa: SIM115 (kept open for the session)
        self.file.write(_wav_header(0))
        self.idx = open(self.idx_path, "a", encoding="utf-8")  # noqa: SIM115
        self.samples = 0                # samples written (and buffered)
        self.expected: int | None = None
        self.buffer = bytearray()

    def write(self, sample_index: int, session_ms: float, pcm: bytes) -> None:
        if self.expected is None or sample_index != self.expected:
            self.idx.write(_dumps({"file_sample": self.samples, "sample_index": int(sample_index),
                                   "session_ms": round(float(session_ms), 1), "t": round(time.time(), 3)}) + "\n")
        n = len(pcm) // 2
        self.buffer += pcm[: 2 * n]
        self.samples += n
        self.expected = int(sample_index) + n
        if len(self.buffer) >= FLUSH_BYTES:
            self.flush()

    def mark_gap(self) -> None:
        self.expected = None

    def flush(self) -> None:
        if self.buffer:
            self.file.write(self.buffer)
            self.buffer.clear()
        pos = self.file.tell()
        self.file.seek(0)
        self.file.write(_wav_header(self.samples * 2))
        self.file.seek(pos)
        self.file.flush()
        self.idx.flush()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.flush()
        for f in (self.file, self.idx):
            with contextlib.suppress(Exception):
                f.close()


class SessionArchive:
    def __init__(self, root: str | Path, session_id: str, *, audio: bool = True, partials: bool = False):
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        self.dir = Path(root).expanduser() / f"{stamp}_{_safe(session_id)}"
        self.audio_dir = self.dir / "audio"
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        self.session_id = session_id
        self.audio_enabled = bool(audio)
        self.partials = bool(partials)
        self.started = time.time()
        self.meta: dict[str, Any] = {"session_id": session_id, "started_utc": stamp, "format": 1,
                                     "sample_rate": SAMPLE_RATE, "phones": {}, "roster": [], "tuning": {}}
        self._phones: dict[str, _PhoneAudio] = {}
        self._events = open(self.dir / "events.jsonl", "a", encoding="utf-8")  # noqa: SIM115
        self._decisions = open(self.dir / "decisions.jsonl", "a", encoding="utf-8")  # noqa: SIM115
        self.closed = False
        self.errors = 0
        self.records = 0
        self._write_meta()

    # -- writers ---------------------------------------------------------------------------------------

    def _guard(self, fn, *args) -> None:
        if self.closed:
            return
        try:
            fn(*args)
        except Exception:
            self.errors += 1

    def audio(self, stream_id: str, sample_index: int, session_ms: float, pcm: bytes) -> None:
        if not self.audio_enabled:
            return
        self._guard(self._audio, str(stream_id), sample_index, session_ms, pcm)

    def _audio(self, stream_id: str, sample_index: int, session_ms: float, pcm: bytes) -> None:
        phone = self._phones.get(stream_id)
        if phone is None:
            phone = self._phones[stream_id] = _PhoneAudio(self.audio_dir, stream_id)
        phone.write(sample_index, session_ms, pcm)

    def gap(self, stream_id: str) -> None:
        phone = self._phones.get(str(stream_id))
        if phone is not None:
            phone.mark_gap()

    def event(self, event_type: str, utterance_id: str | None, values: dict) -> None:
        if event_type == "utterance.partial" and not self.partials:
            return
        self._guard(self._line, self._events, {"t": round(time.time(), 3), "type": event_type,
                                               "utterance_id": utterance_id, **values})

    def decision(self, record: dict) -> None:
        self._guard(self._line, self._decisions, {"t": round(time.time(), 3), **record})

    def _line(self, f, record: dict) -> None:
        f.write(_dumps(record) + "\n")
        self.records += 1

    def update_meta(self, **values: Any) -> None:
        if self.closed:
            return
        self.meta.update(values)
        self._guard(self._write_meta)

    def _write_meta(self) -> None:
        tmp = self.dir / "meta.json.tmp"
        tmp.write_text(json.dumps(self.meta, ensure_ascii=False, indent=1, default=_json_default), encoding="utf-8")
        tmp.replace(self.dir / "meta.json")

    def flush(self) -> None:
        if self.closed:
            return
        for phone in list(self._phones.values()):
            self._guard(phone.flush)
        for f in (self._events, self._decisions):
            self._guard(f.flush)

    def size_bytes(self) -> int:
        total = 0
        with contextlib.suppress(Exception):
            for path in self.dir.rglob("*"):
                if path.is_file():
                    total += path.stat().st_size
        return total

    def status(self) -> dict:
        return {"enabled": True, "dir": str(self.dir), "audio": self.audio_enabled,
                "phones": len(self._phones), "records": self.records, "errors": self.errors,
                "audio_s": round(sum(p.samples for p in self._phones.values()) / SAMPLE_RATE, 1)}

    # -- close -----------------------------------------------------------------------------------------

    def close(self, *, erase: bool, summary: dict | None = None) -> None:
        if self.closed:
            if erase:
                shutil.rmtree(self.dir, ignore_errors=True)
            return
        for phone in list(self._phones.values()):
            phone.close()
        for f in (self._events, self._decisions):
            with contextlib.suppress(Exception):
                f.close()
        self.closed = True
        if erase:
            shutil.rmtree(self.dir, ignore_errors=True)
            return
        with contextlib.suppress(Exception):
            self.meta.update(ended_utc=datetime.now(UTC).strftime("%Y%m%d_%H%M%S"),
                             duration_s=round(time.time() - self.started, 1),
                             audio_files={sid: {"file": p.path.name, "samples": p.samples}
                                          for sid, p in self._phones.items()},
                             summary=summary or {})
            self._write_meta()
        with contextlib.suppress(Exception):
            self._write_transcript()

    def _write_transcript(self) -> None:
        """transcript.json: last final revision of every utterance merged with its classification."""
        rows: dict[str, dict] = {}
        order: list[str] = []
        with open(self.dir / "events.jsonl", encoding="utf-8") as f:
            for line in f:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                uid = ev.get("utterance_id")
                if not uid:
                    continue
                if ev.get("type") == "utterance.final":
                    if uid not in rows:
                        order.append(uid)
                    meta = ev.get("metadata") or {}
                    rows[uid] = {**rows.get(uid, {}), "utterance_id": uid, "start_ms": ev.get("start_ms"),
                                 "end_ms": ev.get("end_ms"), "raw_text": ev.get("text"),
                                 "person_id": ev.get("person_id"), "speaker_confidence": ev.get("speaker_confidence"),
                                 "attribution": meta.get("attribution"), "overlap": ev.get("overlap"),
                                 "primary_stream_id": ev.get("primary_stream_id"),
                                 "alternatives": meta.get("alternatives"), "speakers": meta.get("speakers")}
                elif ev.get("type") == "utterance.classification" and uid in rows:
                    meta = ev.get("metadata") or {}
                    cur = meta.get("curation") or {}
                    rows[uid].update(curated_text=ev.get("corrected_text") or cur.get("text") or ev.get("text"),
                                     category=ev.get("category"), category_confidence=ev.get("confidence"),
                                     curated_person_id=ev.get("person_id", rows[uid].get("person_id")),
                                     discard=cur.get("discard"), curation=cur or None)
        out = sorted((rows[u] for u in order), key=lambda r: (r.get("start_ms") or 0))
        (self.dir / "transcript.json").write_text(json.dumps({"session_id": self.session_id, "utterances": out},
                                                             ensure_ascii=False, indent=1, default=_json_default),
                                                  encoding="utf-8")


def erase_archives(root: str | Path, *, person_ids=(), stream_ids=(), session_ids=()) -> int:
    """Erasure of the archives already closed, which no table in memory answers for. Audio and texts mix
    everybody, so an archive holding the person or the phone goes as a whole. Returns how many went."""
    people, streams, sessions = ({str(item) for item in group} for group in (person_ids, stream_ids, session_ids))
    erased = 0
    for directory in Path(root).expanduser().glob("*/"):
        try:
            meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        phones = meta.get("phones") or {}
        held = {str(phone.get("owner")) for phone in phones.values() if isinstance(phone, dict)}
        held |= {str(entry.get("person_id")) for entry in meta.get("roster") or [] if isinstance(entry, dict)}
        if str(meta.get("session_id")) in sessions or streams & set(phones) or people & held:
            shutil.rmtree(directory, ignore_errors=True)
            erased += 1
    return erased


__all__ = ["SessionArchive", "erase_archives"]
