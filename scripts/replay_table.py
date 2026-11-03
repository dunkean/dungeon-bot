#!/usr/bin/env python3
"""Offline replay of simulated multi-phone tables through the table pipeline (TableSession).

Feeds the aligned phone recordings of scripts/simulate_table.py, interleaved in 20 ms packets like
live capture, into dungeonbot_worker.table.engine.TableSession with the shared ASRScheduler, then
scores the utterance.final events against the SUMM-RE references. No LLM, no network, no audio
written anywhere (the report holds numbers only, plus optional hypotheses with --dump-text).

Data layout:
  <table>/<meeting>/<scenario>/phone_<spk>.wav   16 kHz mono PCM16, all phones aligned
  <table>/<meeting>/<scenario>/layout.json       speakers/owners, phone_note, phone_gain_db, ...
  <tracks>/<meeting>/<spk>.json                  {"segments": [{start, end, transcript}, ...]}
  <rttm_dir>/<meeting>.rttm                      reference turns

Report per scenario: duplicates (single-speaker time covered by >= 2 utterances), coverage, WER,
attribution correct/wrong/unknown (vs the majority reference speaker), overlap handling (reference
overlap time with >= 2 simultaneous utterances, overlap flag precision), latency p50/p95 (speech
end -> raw final), ASR backlog (max/p95), GPU-s per audio-s (sum of ASR run time / audio length).

Usage (repo root):
  services/gpu-worker/.venv/bin/python scripts/replay_table.py --meetings 007a_ECRH \\
      --scenarios nominal messy --asr mock --minutes 5 --speed 0 --output replay.json
  ... --asr whisper --embedding wespeaker --vad silero --phones 7 --set asr_streams=3 --set presence_l1=0.1
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import wave
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
for extra in ("services/gpu-worker", "packages/contracts", "scripts"):
    path = str(ROOT / extra)
    if path not in sys.path:
        sys.path.insert(0, path)

from eval_table import (  # noqa: E402  (scripts/ on sys.path)
    coverage_metrics,
    edit_distance,
    majority_speaker,
    norm_words,
    read_rttm,
    solo_segments,
)

FS = 16000
PACKET = 320                       # 20 ms, like the phones
DEFAULT_DATA = Path.home() / "dbeval"
EMBEDDING_ONNX = ROOT / "models/ecapa.onnx"
EMBEDDING_SHA = "d71b85d9b48058ef68004f04f1b78acebefb9dfcf542e19b976a12a5ad1f10b0"


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as f:
        assert f.getframerate() == FS and f.getsampwidth() == 2 and f.getnchannels() == 1, path
        return np.frombuffer(f.readframes(f.getnframes()), dtype="<i2").copy()


def parse_value(raw: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def percentile(values, q):
    return round(float(np.percentile(values, q)), 1) if len(values) else None


# ------------------------------------------------------------------------------------------ engine
class Collector:
    """emit / next_revision_peek of TableDeps: keeps the events in RAM, numbers the revisions."""

    def __init__(self, session_id: str):
        self.session_id = session_id
        self.events: list[dict] = []
        self.revisions: dict[str, int] = {}
        self.emitted_at: dict[str, float] = {}

    def peek(self, utterance_id: str) -> int:
        return self.revisions.get(utterance_id, 0)

    async def emit(self, event_type: str, utterance_id: str | None, values: dict) -> None:
        revision = 1
        if utterance_id:
            revision = self.revisions.get(utterance_id, 0) + 1
            self.revisions[utterance_id] = revision
        self.events.append({"event_type": event_type, "utterance_id": utterance_id, "revision": revision,
                            "wall": time.monotonic(), **values})


class TimedBackend:
    """Wraps the Whisper backend to measure the GPU (run) time of every transcribe() call."""

    def __init__(self, backend):
        self.backend = backend
        self.model_id = getattr(backend, "model_id", "unknown")
        self.run_s = 0.0
        self.audio_s = 0.0
        self.calls = 0

    def warmup(self):
        warm = getattr(self.backend, "warmup", None)
        if callable(warm):
            warm()

    def transcribe(self, audio, **kwargs):
        started = time.perf_counter()
        try:
            return self.backend.transcribe(audio, **kwargs)
        finally:
            self.run_s += time.perf_counter() - started
            self.audio_s += len(audio) / FS
            self.calls += 1

    def __getattr__(self, name):
        return getattr(self.backend, name)


def build_backend_factory(kind: str, timed: list[TimedBackend], mock_delay: float):
    from dungeonbot_worker.adapters.whisper_table import MockTableASR, TableWhisper

    def factory(model: str, compute_type: str, concurrency: int):
        if kind == "mock":
            backend = MockTableASR(model, compute_type, concurrency, "fr", delay_per_audio_s=mock_delay)
        else:
            backend = TableWhisper(model, compute_type, concurrency, "fr", device="cuda")
        wrapped = TimedBackend(backend)
        timed.append(wrapped)
        return wrapped

    return factory


def build_embedding(kind: str):
    from dungeonbot_worker.adapters.voice import MockEmbedding

    if kind == "mock":
        return MockEmbedding()
    from dungeonbot_worker.adapters.voice import WeSpeakerONNX
    from dungeonbot_worker.config import WorkerSettings

    config = WorkerSettings(app_mode="test", embedding_backend="wespeaker_onnx",
                            embedding_onnx_path=str(EMBEDDING_ONNX), embedding_sha256=EMBEDDING_SHA,
                            llm_provider="disabled", remote_llm_enabled=False)
    return WeSpeakerONNX(config)


def build_vad_factory(kind: str):
    from dungeonbot_worker.adapters.voice import MockVAD, SileroBackend

    return (lambda: MockVAD()) if kind == "mock" else SileroBackend().open


def enroll(embedding, phone_pcm: np.ndarray, solos, owner: str, max_seconds: float = 35.0):
    """Voiceprint candidate of `owner` from their solo speech on their own phone (lobby enrollment)."""
    vectors, seconds, used = [], 0.0, []
    for s, e, k in solos:
        if k != owner:
            continue
        if seconds >= max_seconds or len(vectors) >= 8:
            break
        piece = phone_pcm[int(s * FS): int(min(e, s + 20) * FS)].astype(np.float32) / 32768
        if len(piece) < FS:
            continue
        vector = embedding.extract(piece)
        if vector is None:
            continue
        vectors.append([float(v) for v in np.asarray(vector).reshape(-1)])
        seconds += len(piece) / FS
        used.append((s, e))
    if not vectors:
        return None, used
    return {"person_id": owner, "model_id": embedding.model_id, "embeddings": vectors}, used


# ------------------------------------------------------------------------------------------ replay
async def replay(args, meeting: str, scenario: str, turns_all, refs) -> dict:
    from dungeonbot_contracts.table_tuning import apply_patch
    from dungeonbot_worker.table.engine import TableDeps, TableSession
    from dungeonbot_worker.table.scheduler import ASRScheduler

    phone_dir = args.table / meeting / scenario
    layout = json.loads((phone_dir / "layout.json").read_text())
    owners = layout.get("speakers") or layout.get("owners")
    if isinstance(owners, dict):
        owners = list(owners.values())
    owners = [str(o) for o in owners]
    if args.phones:
        owners = owners[: args.phones]
    full = {o: read_wav(phone_dir / f"phone_{o}.wav") for o in owners}
    length = min(len(v) for v in full.values())
    full_seconds = length / FS
    turns_all = [(s, min(e, full_seconds), k) for s, e, k in turns_all if s < full_seconds]
    if args.minutes:
        length = min(length, int(args.minutes * 60 * FS))
    seconds = length / FS
    turns = [(s, min(e, seconds), k) for s, e, k in turns_all if s < seconds]

    tuning = apply_patch({}, {k: parse_value(v) for k, v in (kv.split("=", 1) for kv in args.set)},
                         preset=args.preset)
    timed: list[TimedBackend] = []
    scheduler = ASRScheduler(build_backend_factory(args.asr, timed, args.mock_delay), model=tuning.asr_model,
                             compute_type=tuning.asr_compute_type, concurrency=tuning.asr_concurrency,
                             language="fr", gpu_probe=lambda: None)
    await scheduler.start()
    embedding = build_embedding(args.embedding)

    # 1) Voiceprints (only on solo speech AFTER the evaluated window when --minutes: train/test split)
    candidates, enrolled_spans = [], defaultdict(list)
    if args.enroll:
        solos_all = solo_segments(turns_all, 1.0)
        solos = [t for t in solos_all if t[0] >= seconds + 1] if args.minutes else solos_all
        for owner in owners:
            cand, used = await asyncio.to_thread(enroll, embedding, full[owner], solos, owner)
            enrolled_spans[owner] = used
            if cand:
                candidates.append(cand)

    # 2) Live replay
    session_id = f"replay-{meeting}-{scenario}"
    sink = Collector(session_id)
    curation_factory = None
    if args.curation:
        # real cloud curation (Haiku = fast tier, Sonnet = --set cur_tier=smart); key from ANTHROPIC_API_KEY
        from dungeonbot_contracts.llm import LLMClient, LLMConfig
        from dungeonbot_worker.curation import CurationBatcher

        client = LLMClient(LLMConfig.from_env())
        if not client.enabled:
            raise SystemExit("--curation needs ANTHROPIC_API_KEY in the environment")

        def curation_factory(table):
            return CurationBatcher(table.session_id, client, publish=table.publish_curation, tuning=table.tuning)
    deps = TableDeps(config=None, embedding=embedding, vad_factory=build_vad_factory(args.vad), scheduler=scheduler,
                     emit=sink.emit, next_revision_peek=sink.peek, curation_factory=curation_factory,
                     classify_fallback=None)
    session = TableSession(session_id, tuning, deps)
    stream_owner = {}
    rng = np.random.default_rng(7)
    skews = {}
    for owner in owners:
        sid = f"phone-{owner}"
        stream_owner[sid] = owner
        session.add_phone(sid, owner)
        skews[sid] = float(rng.uniform(0, args.skew_ms)) if args.skew_ms > 0 else 0.0
    session.set_people(roster=[{"person_id": o, "name": o, "character": None, "role": "player"} for o in owners],
                       candidates=candidates, dictionary=[], remote_opt_in=False)
    backlog: list[float] = []
    tick_cpu: list[float] = []
    if args.speed > 0:
        await session.start()  # live tick task

    # 1b) Simulated lobby introduction round (calibration): every owner talks alone for
    # --calibrate seconds before the game, taken from their solo speech outside the evaluated window.
    prefix = 0
    cal_marks: dict[int, tuple[str, str]] = {}   # packet offset -> (op, owner)
    calibration_report = []
    if args.calibrate > 0:
        solos_all = solo_segments(turns_all, 1.0)
        pool = [t for t in solos_all if t[0] >= seconds + 1] if args.minutes else solos_all
        gap = np.random.default_rng(3).normal(0, 4, int(0.6 * FS)).astype(np.int16)
        pieces = {o: [] for o in owners}
        cursor = 0
        for owner in owners:
            spans, got = [], 0.0
            for s, e, k in pool:
                if k != owner or got >= args.calibrate:
                    continue
                take = min(e - s, args.calibrate - got)
                spans.append((s, s + take))
                got += take
            if not spans:
                continue
            for o in owners:
                pieces[o].append(gap)
            cursor += len(gap)
            cal_marks[cursor] = ("start_step", owner)
            for s, e in spans:
                a, b = int(s * FS), int(e * FS)
                b = a + (b - a) // PACKET * PACKET
                for o in owners:
                    pieces[o].append(full[o][a:b])
                cursor += b - a
            cal_marks[cursor] = ("end_step", owner)
        if cursor:
            for o in owners:
                pieces[o].append(gap)
            cursor += len(gap)
            prefix = cursor
            full = {o: np.concatenate([*pieces[o], full[o][:length]]) for o in owners}

    def calibration_op(op: str, owner: str) -> None:
        if op == "start_step":
            session.calibration({"op": "start_step", "step_id": f"cal-{owner}", "person_id": owner, "style": "player"})
        else:
            while session.pump():
                pass
            calibration_report.append(session.calibration({"op": "end_step", "step_id": f"cal-{owner}"}))

    started = time.perf_counter()
    for offset in range(0, prefix + length - PACKET + 1, PACKET):
        if offset in cal_marks:
            calibration_op(*cal_marks[offset])
        for owner in owners:
            sid = f"phone-{owner}"
            pcm = full[owner][offset: offset + PACKET].astype("<i2").tobytes()
            session.ingest(sid, offset, skews[sid] + offset / 16, pcm)
        audio_t = (offset + PACKET) / FS
        if args.speed > 0:
            ahead = audio_t / args.speed - (time.perf_counter() - started)
            if ahead > 0:
                await asyncio.sleep(ahead)
        elif (offset // PACKET) % 25 == 24:
            # as fast as possible: drive the tick ourselves, never let the ring overrun unprocessed slots
            while session.pump():
                await asyncio.sleep(0)
            await asyncio.sleep(0)
            # keep the ASR backlog bounded like live (otherwise partials/alternatives all get shed)
            while scheduler.backlog_ms() > tuning.asr_max_backlog_ms * 0.5:
                await asyncio.sleep(0.02)
        if (offset // PACKET) % 50 == 0:
            backlog.append(float(scheduler.backlog_ms()))
    status = session.status()
    tick_cpu = [status["latency"].get("tick_cpu_ms_p50"), status["latency"].get("tick_cpu_ms_p95")]
    await session.close(erase=False)  # flush: closes the open tracks, awaits their ASR
    curation_metrics = session.batcher.metrics() if getattr(session, "batcher", None) is not None else None
    elapsed = time.perf_counter() - started
    asr_metrics = scheduler.metrics()
    await scheduler.close()

    # 3) Scoring (last revision of every utterance.final)
    finals: dict[str, dict] = {}
    prefix_ms = prefix * 1000 / FS
    for ev in sink.events:
        if ev["event_type"] == "utterance.final":
            if prefix_ms:
                if ev["end_ms"] <= prefix_ms:      # calibration speech, not scored
                    finals.pop(ev["utterance_id"], None)
                    continue
                ev = {**ev, "start_ms": max(0.0, ev["start_ms"] - prefix_ms), "end_ms": ev["end_ms"] - prefix_ms}
            finals[ev["utterance_id"]] = ev
    utts = sorted(finals.values(), key=lambda ev: ev["start_ms"])
    texts = [u for u in utts if u["text"].strip()]
    report: dict[str, Any] = {
        "meeting": meeting, "scenario": scenario, "phones": len(owners), "minutes": round(seconds / 60, 2),
        "asr": args.asr, "embedding": args.embedding, "vad": args.vad, "speed": args.speed,
        "replay_rtf": round(elapsed / seconds, 3), "tuning_overrides": args.set, "preset": args.preset,
        "layout": {k: layout[k] for k in ("phone_note", "phone_gain_db", "rt60", "owner_is_closest") if k in layout},
        "voiceprints": len(candidates),
        "calibration": [{k: r.get(k) for k in ("person_id", "ok", "reason", "speech_s", "snr_db", "best_stream_id",
                                               "voiceprint")} for r in calibration_report],
    }
    counters = status.get("counters", {})
    report["utterances"] = {"finals": len(utts), "with_text": len(texts),
                            "overlap_flagged": sum(bool(u.get("overlap")) for u in utts),
                            "anonymous": sum(u.get("person_id") is None for u in texts),
                            "splits": counters.get("splits"), "counters": counters}
    report.update(coverage_metrics(turns, texts, seconds))

    # duplicates in the strict sense: two utterances attributed to the same reference speaker that overlap
    dup_pairs = 0
    for i, a in enumerate(texts):
        for b in texts[i + 1:]:
            if b["start_ms"] >= a["end_ms"]:
                break
            ov = (min(a["end_ms"], b["end_ms"]) - b["start_ms"]) / 1000
            ka, _ = majority_speaker(turns, a["start_ms"] / 1000, a["end_ms"] / 1000)
            kb, _ = majority_speaker(turns, b["start_ms"] / 1000, b["end_ms"] / 1000)
            if ov > 0.5 and ka is not None and ka == kb:
                dup_pairs += 1
    report["duplicate_pairs_same_speaker"] = dup_pairs

    # overlap handling: reference time where >= 2 people talk, covered by >= 2 simultaneous utterances
    frames = int(seconds * 100)
    n_ref = np.zeros(frames, dtype=np.int16)
    for s, e, _ in turns:
        n_ref[int(s * 100): int(e * 100)] += 1
    n_hyp = np.zeros(frames, dtype=np.int16)
    for u in texts:
        n_hyp[int(u["start_ms"] / 10): int(u["end_ms"] / 10)] += 1
    multi = n_ref >= 2
    flagged = [u for u in texts if u.get("overlap")]
    flag_ok = 0
    for u in flagged:
        a, b = int(u["start_ms"] / 10), int(u["end_ms"] / 10)
        flag_ok += bool(multi[a:b].any())
    report["overlap"] = {
        "reference_overlap_share": round(float(multi.mean()), 3) if frames else None,
        "overlap_time_with_2plus_utterances": round(float((n_hyp[multi] >= 2).mean()), 3) if multi.any() else None,
        "flag_precision": round(flag_ok / len(flagged), 3) if flagged else None,
    }

    # attribution (utterances inside the enrollment spans are excluded)
    def in_enrollment(u, spk):
        return any(s <= u["end_ms"] / 1000 and e >= u["start_ms"] / 1000 for s, e in enrolled_spans.get(spk, []))

    tally, owner_tally = Counter(), Counter()
    by_method: dict[str, Counter] = defaultdict(Counter)
    hyp_by_speaker = defaultdict(list)
    for u in texts:
        spk, _ = majority_speaker(turns, u["start_ms"] / 1000, u["end_ms"] / 1000)
        if spk is None:
            tally["no_reference_speech"] += 1
            continue
        hyp_by_speaker[spk].append(u["text"])
        if in_enrollment(u, spk):
            continue
        pid = u.get("person_id")
        verdict = "correct" if pid == spk else "unknown" if pid is None else "wrong"
        tally[verdict] += 1
        by_method[(u.get("metadata") or {}).get("attribution") or "none"][verdict] += 1
        owner_tally["correct" if stream_owner.get(str(u.get("primary_stream_id"))) == spk else "wrong"] += 1
    n = sum(v for k, v in tally.items() if k != "no_reference_speech") or 1
    report["attribution"] = {k: round(tally[k] / n, 3) for k in ("correct", "unknown", "wrong")}
    report["attribution"].update(n=n, no_reference_speech=tally["no_reference_speech"],
                                 by_method={k: dict(v) for k, v in by_method.items()},
                                 primary_phone_owner_correct=round(owner_tally["correct"] / n, 3))

    # WER per speaker (meaningless with --asr mock: reported anyway for the pipeline shape)
    wer, tot_err, tot_ref = {}, 0, 0
    for spk in owners:
        ref_words = [w for seg in refs.get(spk, []) if seg["start"] < seconds for w in norm_words(seg["transcript"])]
        hyp_words = [w for t in hyp_by_speaker.get(spk, []) for w in norm_words(t)]
        err = edit_distance(ref_words, hyp_words)
        wer[spk] = round(err / max(1, len(ref_words)), 3)
        tot_err += err
        tot_ref += len(ref_words)
    report["wer"] = {"overall": round(tot_err / max(1, tot_ref), 3), "per_speaker": wer, "ref_words": tot_ref,
                     "meaningful": args.asr != "mock"}
    report["text_quality"] = text_quality(refs, owners, turns, texts, seconds)
    if args.curation:
        report["curation"] = curated_report(sink.events, texts, refs, owners, turns, seconds, curation_metrics,
                                            in_enrollment, report)

    # latency / load
    lags = [u["metadata"]["timing"]["speech_end_lag_ms"] for u in utts
            if (u.get("metadata") or {}).get("timing", {}).get("speech_end_lag_ms") is not None]
    run_s = sum(t.run_s for t in timed)
    report["latency"] = {"speech_end_to_raw_ms_p50": percentile(lags, 50),
                         "speech_end_to_raw_ms_p95": percentile(lags, 95),
                         "tick_cpu_ms_p50_p95": tick_cpu,
                         "note": "wall-clock lags are only meaningful with --speed 1"}
    report["asr_load"] = {"backlog_ms_max": max(backlog) if backlog else 0.0,
                          "backlog_ms_p95": percentile(backlog, 95),
                          "jobs": asr_metrics.get("jobs"), "by_label": asr_metrics.get("by_label"),
                          "dropped_partials": asr_metrics.get("dropped_partials"),
                          "dropped_alternatives": asr_metrics.get("dropped_alternatives"),
                          "filtered": asr_metrics.get("filtered"), "errors": asr_metrics.get("errors"),
                          "decoded_audio_s": round(sum(t.audio_s for t in timed), 1),
                          "gpu_s_per_audio_s": round(run_s / seconds, 3)}
    report["presence"] = {k: status["presence"].get(k) for k in ("learned_tracks", "overlap_rejections",
                                                                  "comodulation_vetoes", "phone_gain_db")}
    if args.dump_text:
        report["hypotheses"] = [{"start_ms": u["start_ms"], "end_ms": u["end_ms"], "person_id": u.get("person_id"),
                                 "primary_stream_id": u.get("primary_stream_id"), "overlap": u.get("overlap"),
                                 "text": u["text"],
                                 "alternatives": (u.get("metadata") or {}).get("alternatives")} for u in utts]
    return report


def curated_report(events, texts, refs, owners, turns, seconds, metrics, in_enrollment, report) -> dict:
    """Same text / attribution metrics on the LLM-curated version (last utterance.classification per utterance)."""
    cls: dict[str, dict] = {}
    for ev in events:
        if ev["event_type"] == "utterance.classification" and ev.get("utterance_id"):
            cls[ev["utterance_id"]] = ev
    curated, kept, examples = [], [], []
    cats, discards, changed_speaker = Counter(), 0, 0
    for u in texts:
        ev = cls.get(u["utterance_id"])
        interp = (ev or {}).get("interpretation") or {}
        cur = ((ev or {}).get("metadata") or {}).get("curation") or {}
        clean = interp.get("clean_text") or u["text"]
        person = (ev or {}).get("person_id", u.get("person_id"))
        row = {**u, "text": clean, "person_id": person}
        curated.append(row)
        if ev is not None:
            cats[interp.get("category")] += 1
            changed_speaker += bool(cur.get("speaker_changed"))
        if cur.get("discard"):
            discards += 1
        else:
            kept.append(row)
        if ev is not None and clean != u["text"] and len(examples) < 12:
            examples.append({"raw": u["text"][:200], "curated": clean[:200], "discard": bool(cur.get("discard"))})
    tally = Counter()
    for u in curated:
        spk, _ = majority_speaker(turns, u["start_ms"] / 1000, u["end_ms"] / 1000)
        if spk is None or in_enrollment(u, spk):
            continue
        pid = u.get("person_id")
        tally["correct" if pid == spk else "unknown" if pid is None else "wrong"] += 1
    n = sum(tally.values()) or 1
    return {"classified": sum(1 for u in texts if u["utterance_id"] in cls), "utterances": len(texts),
            "text_quality": text_quality(refs, owners, turns, curated, seconds),
            "text_quality_kept": text_quality(refs, owners, turns, kept, seconds),
            "attribution_correct": round(tally["correct"] / n, 3),
            "attribution_correct_before": report["attribution"]["correct"],
            "speaker_changes": changed_speaker, "discarded": discards, "categories": dict(cats),
            "metrics": metrics, "examples": examples}


def text_quality(refs, owners, turns, texts, seconds, edge_s: float = 0.15) -> dict:
    """Speaker-agnostic text diagnostics from the reference word timestamps.

    global_wer   all hypotheses in time order vs all reference words in time order (attribution-free)
    local_*      per utterance: reference words (any speaker) whose midpoint is inside [start, end] +/- edge
                 vs the chosen text / the best phone alternative (oracle) / the loudest phone alternative
    missed_share reference words not inside any utterance window (segmentation / VAD loss)
    clean/mixed  local WER of utterances whose reference speech is >= 90 % one speaker vs the others
    """
    ref = []
    for spk in owners:
        for seg in refs.get(spk, []):
            if seg["start"] >= seconds:
                continue
            for w in seg.get("words") or []:
                mid = (w["start"] + w["end"]) / 2
                if mid < seconds:
                    ref.extend((mid, tok, spk) for tok in norm_words(w["word"]))
    ref.sort()
    if not ref:
        return {}
    mids = np.array([r[0] for r in ref])
    covered = np.zeros(len(ref), dtype=bool)
    acc = Counter()
    for u in texts:
        a, b = u["start_ms"] / 1000 - edge_s, u["end_ms"] / 1000 + edge_s
        i0, i1 = int(np.searchsorted(mids, a)), int(np.searchsorted(mids, b))
        covered[i0:i1] = True
        local = [ref[i][1] for i in range(i0, i1)]
        hyp = norm_words(u["text"])
        err = edit_distance(local, hyp)
        alts = [x for x in ((u.get("metadata") or {}).get("alternatives") or []) if x.get("text")]
        alt_errs = [edit_distance(local, norm_words(x["text"])) for x in alts] or [err]
        loud = max(alts, key=lambda x: x.get("level_db") or -1e9) if alts else None
        loud_err = edit_distance(local, norm_words(loud["text"])) if loud else err
        _, share = majority_speaker(turns, u["start_ms"] / 1000, u["end_ms"] / 1000)
        kind = "clean" if share >= 0.9 else "mixed"
        acc["ref"] += len(local)
        acc["hyp"] += len(hyp)
        acc["err"] += err
        acc["oracle"] += min(alt_errs)
        acc["loud"] += loud_err
        acc[f"{kind}_ref"] += len(local)
        acc[f"{kind}_err"] += err
        acc[f"{kind}_n"] += 1
    hyp_all = [w for u in sorted(texts, key=lambda u: u["start_ms"]) for w in norm_words(u["text"])]
    ref_all = [r[1] for r in ref]
    g = edit_distance(ref_all, hyp_all)

    def rate(e, n):
        return round(acc[e] / max(1, acc[n]), 3)
    return {"global_wer": round(g / max(1, len(ref_all)), 3), "ref_words": len(ref_all), "hyp_words": len(hyp_all),
            "missed_share": round(float(1 - covered.mean()), 3),
            "local_wer": rate("err", "ref"), "local_wer_oracle_alt": rate("oracle", "ref"),
            "local_wer_loudest": rate("loud", "ref"), "local_hyp_ref_ratio": rate("hyp", "ref"),
            "clean_wer": rate("clean_err", "clean_ref"), "clean_n": acc["clean_n"],
            "mixed_wer": rate("mixed_err", "mixed_ref"), "mixed_n": acc["mixed_n"]}


async def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--table", type=Path, default=DEFAULT_DATA / "table")
    ap.add_argument("--tracks", type=Path, default=DEFAULT_DATA / "tracks")
    ap.add_argument("--rttm-dir", type=Path, default=DEFAULT_DATA / "summre")
    ap.add_argument("--meetings", nargs="+", required=True)
    ap.add_argument("--scenarios", nargs="+", default=["nominal", "messy"])
    ap.add_argument("--asr", choices=["mock", "whisper"], default="mock")
    ap.add_argument("--mock-delay", type=float, default=0.0, help="mock ASR seconds per audio second (GPU stand-in)")
    ap.add_argument("--embedding", choices=["mock", "wespeaker"], default="mock")
    ap.add_argument("--vad", choices=["mock", "silero"], default="mock",
                    help="VAD factory for vad_mode=silero (vad_mode=energy ignores it)")
    ap.add_argument("--enroll", choices=["auto", "yes", "no"], default="auto",
                    help="voiceprints from solo speech; auto = only with a real embedding (MockEmbedding is a "
                         "spectral fixture, not biometric: its 'voiceprints' would overrule presence at random)")
    ap.add_argument("--calibrate", type=float, default=0,
                    help="simulate the lobby introduction round: N s of solo speech per owner before the game")
    ap.add_argument("--phones", type=int, default=0, help="use the first N phones only")
    ap.add_argument("--minutes", type=float, default=0)
    ap.add_argument("--speed", type=float, default=0, help="1 = real time, 0 = as fast as possible")
    ap.add_argument("--skew-ms", type=float, default=0, help="random per-phone clock offset (0..N ms)")
    ap.add_argument("--preset", default=None)
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="TableTuning override")
    ap.add_argument("--dump-text", action="store_true", help="include the hypotheses in the JSON report")
    ap.add_argument("--curation", action="store_true",
                    help="real LLM curation (ANTHROPIC_API_KEY; Haiku, or Sonnet with --set cur_tier=smart)")
    ap.add_argument("--output", type=Path)
    args = ap.parse_args()
    args.enroll = args.enroll == "yes" or (args.enroll == "auto" and args.embedding != "mock")

    reports = []
    for meeting in args.meetings:
        turns = read_rttm(args.rttm_dir / f"{meeting}.rttm")
        refs = {js.stem: json.loads(js.read_text())["segments"] for js in (args.tracks / meeting).glob("*.json")}
        for scenario in args.scenarios:
            report = await replay(args, meeting, scenario, turns, refs)
            summary = {k: report[k] for k in ("meeting", "scenario", "phones", "speech_coverage",
                                              "duplicate_time_share", "attribution", "wer", "text_quality",
                                              "latency", "asr_load")
                       if k in report}
            if "curation" in report:
                summary["curation"] = {k: v for k, v in report["curation"].items() if k != "examples"}
            print(json.dumps(summary, ensure_ascii=False), flush=True)
            reports.append(report)
            if args.output:
                args.output.write_text(json.dumps(reports, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
