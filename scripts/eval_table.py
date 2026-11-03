#!/usr/bin/env python3
"""Multi-phone table evaluation through the REAL worker pipeline (local models only, no LLM).

Feeds the N simulated phone streams of scripts/simulate_table.py, interleaved in time like live
capture, into dungeonbot_worker.pipeline.SessionPipeline (Silero VAD, Nemotron-3 streaming
diarization per phone, WeSpeaker embeddings, faster-whisper ASR, multi-device Fusion).
Classification is disabled (llm_provider=disabled): zero cloud/API calls.

Each player is enrolled with the worker's real enroll() on ~35 s of their own solo speech as
captured BY THEIR OWN PHONE (what the lobby enrollment does), then identified live.

Measures (on the surviving transcript = last utterance.final per id minus superseded ones):
  * coverage  : share of reference speech time covered by >=1 surviving non-empty utterance
  * duplicates: share of reference single-speaker time covered by >=2 surviving utterances
                from different phones (fusion failures) + count of merges performed
  * attribution of surviving utterances (vs majority reference speaker):
        engine  = voiceprint person_id (correct / unknown / wrong)
        owner   = naive "owner of the primary phone"
  * WER per speaker (SUMM-RE manual transcripts, fillers/markers stripped), surviving
    utterances assigned to their majority reference speaker, so duplicates and losses count
  * loudest-phone heuristic on reference solo turns (raw and per-phone gain-calibrated):
    does the phone with the most energy belong to the speaker?
  * voiceprint threshold sweep (offline, same embeddings): correct/unknown/wrong per threshold

Usage (repo root, GPU worker venv):
  services/gpu-worker/.venv/bin/python scripts/eval_table.py ~/dbeval/table ~/dbeval/tracks \
      ~/dbeval/summre --meetings 007a_ECRH --scenarios nominal messy --minutes 10 --output out.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
import unicodedata
import wave
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
for extra in ("services/gpu-worker", "packages/contracts"):
    sys.path.insert(0, str(ROOT / extra))

FS = 16000
PACKET = 640  # 40 ms, the largest frame the protocol accepts


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as f:
        assert f.getframerate() == FS and f.getsampwidth() == 2
        return np.frombuffer(f.readframes(f.getnframes()), dtype="<i2").copy()


def read_rttm(path: Path):
    turns = []
    for line in path.read_text().splitlines():
        p = line.split()
        if p and p[0] == "SPEAKER":
            s, d = float(p[3]), float(p[4])
            turns.append((s, s + d, p[7]))
    return sorted(turns)


def solo_segments(turns, min_len):
    out = []
    for s, e, k in turns:
        if e - s < min_len + 0.2:
            continue
        if any(s2 < e and e2 > s and k2 != k for s2, e2, k2 in turns):
            continue
        out.append((s + 0.1, e - 0.1, k))
    return out


# ---------------------------------------------------------------- text normalisation / WER
FILLERS = {"euh", "heu", "hum", "hm", "mh", "mhm", "bah", "ah", "oh", "hein", "pff", "ouf"}


def norm_words(text: str):
    text = unicodedata.normalize("NFC", text.lower())
    text = text.replace("_", " ").replace("’", "'")
    text = re.sub(r"[*#@\[\]{}()<>]", " ", text)
    text = re.sub(r"[^\w' -]", " ", text)
    text = text.replace("'", "' ")
    words = [w.strip("-'") + ("'" if w.endswith("'") else "") for w in text.split()]
    return [w for w in words if w and w.strip("'") and w.strip("'") not in FILLERS]


def edit_distance(ref, hyp):
    d = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        prev, d[0] = d[0], i
        for j, h in enumerate(hyp, 1):
            cur = min(d[j] + 1, d[j - 1] + 1, prev + (r != h))
            prev, d[j] = d[j], cur
    return d[-1]


def text_similarity(a: str, b: str) -> float:
    from difflib import SequenceMatcher

    wa, wb = norm_words(a), norm_words(b)
    if not wa or not wb:
        return 0.0
    return SequenceMatcher(None, wa, wb, autojunk=False).ratio()


def gate_summary(log):
    if not log:
        return {"pairs": 0}
    n = len(log)
    cos = [g["cosine"] for g in log if "cosine" in g]
    cor = [g["correlation"] for g in log]
    txt = [g["text_sim"] for g in log if not g["empty_text"]]
    return {
        "pairs": n,
        "overlap_flag": round(sum(g["overlap_flag"] for g in log) / n, 3),
        "embedding_missing": round(sum(g["embedding_missing"] for g in log) / n, 3),
        "person_conflict": round(sum(g["person_conflict"] for g in log) / n, 3),
        "empty_text": round(sum(g["empty_text"] for g in log) / n, 3),
        "cosine_p10_p50_p90": [round(float(np.percentile(cos, q)), 3) for q in (10, 50, 90)] if cos else None,
        "cosine_ge_0.88": round(sum(c >= 0.88 for c in cos) / max(1, len(cos)), 3),
        "correlation_p10_p50_p90": [round(float(np.percentile(cor, q)), 3) for q in (10, 50, 90)],
        "correlation_ge_0.60": round(sum(c >= 0.60 for c in cor) / n, 3),
        "text_sim_p10_p50_p90": [round(float(np.percentile(txt, q)), 3) for q in (10, 50, 90)] if txt else None,
    }


# ---------------------------------------------------------------- engine
class Sink:
    def __init__(self):
        self.events = []

    async def publish(self, event):
        self.events.append(event)

    async def drain(self, *_):
        return None


def build(config_overrides):
    from dungeonbot_worker.adapters.asr import WhisperBackend, WhisperStream
    from dungeonbot_worker.config import WorkerSettings
    from dungeonbot_worker.main import load_adapters

    config = WorkerSettings(
        app_mode="test", asr_backend="faster_whisper", asr_model="large-v3-turbo", asr_language="fr",
        diar_backend="nemotron3", embedding_backend="wespeaker_onnx",
        embedding_onnx_path=str(ROOT / "models/ecapa.onnx"),
        embedding_sha256="d71b85d9b48058ef68004f04f1b78acebefb9dfcf542e19b976a12a5ad1f10b0",
        llm_provider="disabled", text_processing_mode="legacy", remote_llm_enabled=False,
        **config_overrides,
    )
    assert config.llm_provider == "disabled" and config.text_processing_mode == "legacy"
    asr, diar, embedding, vad_factory = load_adapters(config)
    assert isinstance(asr, WhisperBackend)

    # Offline replay runs faster than real time: skip the 2-second partial re-decodes (they only
    # serve live display latency); the final decode on the whole turn is unchanged.
    class FinalOnlyStream(WhisperStream):
        async def feed(self, pcm):
            if len(self.audio) + len(pcm) > 25 * 32000:
                raise RuntimeError("fallback ASR buffer exceeded")
            self.audio.extend(pcm)

    async def open_final_only(callback, backend=asr):
        return FinalOnlyStream(backend, callback)

    asr.open = open_final_only
    return config, asr, diar, embedding, vad_factory


async def enroll_owner(engine_ns, phone_pcm, solos, owner, max_seconds=35):
    from dungeonbot_worker.pipeline import enroll

    takes, seconds, used = [], 0.0, []
    for s, e, k in solos:
        if k != owner:
            continue
        if seconds >= max_seconds or len(takes) >= 8:
            break
        piece = phone_pcm[int(s * FS): int(min(e, s + 20) * FS)]
        takes.append(np.concatenate((piece, np.zeros(1600, dtype=np.int16))))
        seconds += len(piece) / FS
        used.append((s, e))
    if not takes:
        return None, {"accepted": False, "speech_s": 0.0, "reason": "no_solo_speech"}, used
    joined = np.concatenate(takes)[: 60 * FS]
    result = await enroll(engine_ns, joined.astype("<i2").tobytes())
    info = {"accepted": result["accepted"], "speech_s": round(result["speech_seconds"], 1),
            "snr": round(result["quality"].get("snr_estimate", 0), 1)}
    if result["quality"].get("mixed_speech"):
        info["mixed"] = True
    if not result["accepted"]:
        return None, info, used
    info["dispersion"] = round(result["quality"]["embedding_dispersion"], 3)
    return {"person_id": owner, "model_id": result["model_id"], "embeddings": result["embeddings"]}, info, used


def majority_speaker(turns, start, end):
    tally = Counter()
    for s, e, k in turns:
        ov = min(e, end) - max(s, start)
        if ov > 0:
            tally[k] += ov
    if not tally:
        return None, 0.0
    k, v = tally.most_common(1)[0]
    return k, v / max(1e-6, end - start)


def coverage_metrics(turns, utts, seconds):
    frames = int(seconds * 100)
    ref = defaultdict(lambda: np.zeros(frames, dtype=bool))
    for s, e, k in turns:
        ref[k][int(s * 100): int(min(e, seconds) * 100)] = True
    any_ref = np.zeros(frames, dtype=bool)
    for v in ref.values():
        any_ref |= v
    n_active = sum(v.astype(np.int16) for v in ref.values()) if ref else np.zeros(frames)
    covered = np.zeros(frames, dtype=np.int16)
    for u in utts:
        if not u["text"].strip():
            continue
        covered[int(u["start_ms"] / 10): int(u["end_ms"] / 10)] += 1
    single = n_active == 1
    return {
        "speech_coverage": round(float((covered[any_ref] > 0).mean()), 3) if any_ref.any() else None,
        "duplicate_time_share": round(float((covered[single] >= 2).mean()), 3) if single.any() else None,
    }


def loudest_phone(phones, owners, turns, seconds):
    """Energy-only attribution on reference solo turns (raw and gain-calibrated)."""
    solos = [t for t in solo_segments(turns, 1.0) if t[1] < seconds]
    frame = 320
    levels = {}
    for o in owners:
        x = phones[o].astype(np.float32) / 32768
        n = len(x) // frame
        levels[o] = 10 * np.log10((x[: n * frame].reshape(n, frame) ** 2).mean(axis=1) + 1e-12)
    # per-phone calibration: median level over all reference speech frames (gain + mean geometry)
    speech = np.zeros(min(len(v) for v in levels.values()), dtype=bool)
    for s, e, _ in turns:
        speech[int(s * 50): int(e * 50)] = True
    offset = {o: float(np.median(levels[o][: len(speech)][speech])) for o in owners}
    raw_ok = cal_ok = total = 0
    per = defaultdict(lambda: [0, 0])
    for s, e, k in solos:
        a, b = int(s * 50), int(e * 50)
        raw = {o: float(np.mean(levels[o][a:b])) for o in owners}
        cal = {o: raw[o] - offset[o] for o in owners}
        total += 1
        raw_ok += max(raw, key=raw.get) == k
        hit = max(cal, key=cal.get) == k
        cal_ok += hit
        per[k][0] += hit
        per[k][1] += 1
    return {"solo_turns": total, "raw_accuracy": round(raw_ok / max(1, total), 3),
            "calibrated_accuracy": round(cal_ok / max(1, total), 3),
            "calibrated_per_speaker": {k: round(v[0] / max(1, v[1]), 2) for k, v in per.items()}}


async def run_scenario(engine, config, phone_dir: Path, turns, refs, minutes, skew_rng, dump_dir=None):
    from dungeonbot_contracts.audio import AudioPacket
    from dungeonbot_worker import fusion as fusion_mod
    from dungeonbot_worker.adapters.voice import normalize
    from dungeonbot_worker.pipeline import SessionPipeline

    layout = json.loads((phone_dir / "layout.json").read_text())
    owners = layout["speakers"]
    full = {o: read_wav(phone_dir / f"phone_{o}.wav") for o in owners}
    length = min(len(v) for v in full.values())
    full_seconds = length / FS
    all_turns = [(s, min(e, full_seconds), k) for s, e, k in turns if s < full_seconds]
    if minutes:
        length = min(length, int(minutes * 60 * FS))
    phones = {o: v[:length] for o, v in full.items()}
    seconds = length / FS
    turns = [(s, min(e, seconds), k) for s, e, k in turns if s < seconds]

    # 1) Enrollment of every player on their own phone (stands in for the lobby's ~30 s reading).
    #    When only a window is evaluated, enroll on solo speech AFTER that window (train/test split).
    solos_all = solo_segments(all_turns, 1.0)
    solos = [t for t in solos_all if t[0] >= seconds + 1] if minutes else solos_all
    candidates, enrollment, enrolled_spans = [], {}, defaultdict(list)
    for owner in owners:
        cand, info, used = await enroll_owner(engine, full[owner], solos, owner)
        enrollment[owner] = info
        enrolled_spans[owner] = used
        if cand:
            candidates.append(cand)

    # 2) Live replay through the real pipeline.
    sink = Sink()
    pipe = SessionPipeline(config, engine.asr, engine.diar, engine.embedding, engine.vad_factory,
                           engine.classifier, sink)
    embeddings = {}
    merges = []
    original_fuse = fusion_mod.Fusion.fuse

    def recording_fuse(self, incoming):
        canonical, superseded = original_fuse(self, incoming)
        if canonical.embedding is not None:
            embeddings[canonical.utterance_id] = np.array(canonical.embedding, dtype=np.float32)
        if superseded:
            merges.append(superseded)
        return canonical, superseded

    fusion_mod.Fusion.fuse = recording_fuse
    gate_log = []
    captured = []
    original_fuse_inner = recording_fuse

    def diagnosing_fuse(self, incoming):
        captured.append({
            "utterance_id": incoming.utterance_id, "stream_id": incoming.stream_id,
            "start_ms": incoming.start_ms, "end_ms": incoming.end_ms, "text": incoming.text,
            "model_id": incoming.model_id, "person_id": incoming.person_id,
            "speaker_confidence": incoming.speaker_confidence, "overlap": incoming.overlap,
            "quality": {k: v for k, v in incoming.quality.items() if isinstance(v, (int, float))},
            "level_db": float(10 * np.log10(np.mean(np.square(incoming.audio.astype(np.float64))) + 1e-12)),
            "embedding": None if incoming.embedding is None else [round(float(v), 5) for v in incoming.embedding],
            "sources": [{k: v for k, v in s.items() if k in ("stream_id", "local_speaker_id", "source_start_sample",
                                                         "source_end_sample", "snr_estimate")} for s in incoming.sources],
        })
        # For each incoming final, log the gates against the best time-overlapping turn of another phone.
        best = None
        for current in self.recent:
            if incoming.stream_id in {s["stream_id"] for s in current.sources}:
                continue
            ov = fusion_mod.temporal_overlap(current, incoming)
            if ov >= 0.3 and (best is None or ov > best[0]):
                best = (ov, current)
        if best is not None:
            ov, current = best
            g = {"time_overlap": round(ov, 2), "overlap_flag": bool(current.overlap or incoming.overlap),
                 "person_conflict": bool(current.person_id and incoming.person_id and current.person_id != incoming.person_id),
                 "embedding_missing": current.embedding is None or incoming.embedding is None,
                 "text_sim": round(text_similarity(current.text, incoming.text), 2),
                 "empty_text": not (current.text.strip() and incoming.text.strip())}
            if not g["embedding_missing"]:
                g["cosine"] = round(float(normalize(current.embedding) @ normalize(incoming.embedding)), 3)
            g["correlation"] = round(fusion_mod.correlation(current, incoming), 3)
            gate_log.append(g)
        return original_fuse_inner(self, incoming)

    fusion_mod.Fusion.fuse = diagnosing_fuse
    session_id = "table-eval"
    devices = {}
    for i, owner in enumerate(owners):
        skew = float(skew_rng.uniform(0, 40))
        devices[owner] = await pipe.open({
            "session_id": session_id, "stream_id": f"phone-{owner}", "anchor_sample": 0, "anchor_ms": skew,
            "alignment_uncertainty_ms": 40, "sample_period_ms": 1 / 16, "candidates": [dict(c) for c in candidates],
            "dictionary": [], "roster": [], "remote_llm_opt_in": False, "owner_person_id": owner,
        })
    started = time.perf_counter()
    try:
        for seq, offset in enumerate(range(0, length - PACKET + 1, PACKET)):
            for owner in owners:
                packet = AudioPacket(seq, offset, phones[owner][offset: offset + PACKET].astype("<i2").tobytes())
                await devices[owner].feed(packet.encode())
        await pipe.stop(session_id)
        if pipe.tasks:
            await asyncio.gather(*list(pipe.tasks), return_exceptions=True)
    finally:
        fusion_mod.Fusion.fuse = original_fuse
    elapsed = time.perf_counter() - started

    finals, superseded = {}, set()
    for ev in sink.events:
        if ev["event_type"] == "utterance.final":
            finals[ev["utterance_id"]] = ev
        elif ev["event_type"] == "utterance.superseded":
            superseded.add(ev["utterance_id"])
    utts = [ev for uid, ev in finals.items() if uid not in superseded]
    utts.sort(key=lambda ev: ev["start_ms"])
    stream_owner = {f"phone-{o}": o for o in owners}

    report = {"phones": len(owners), "minutes": round(seconds / 60, 1), "replay_rtf": round(elapsed / seconds, 3),
              "layout": {k: layout[k] for k in ("rt60", "phone_note", "phone_gain_db", "owner_is_closest")},
              "enrollment": enrollment}
    texts = [u for u in utts if u["text"].strip()]
    report["utterances"] = {"surviving": len(utts), "with_text": len(texts), "merged_duplicates": len(merges),
                            "overlap_unresolved": sum(1 for u in utts if u.get("model_id") == "overlap-unresolved")}
    report["fusion_gates"] = gate_summary(gate_log)
    report.update(coverage_metrics(turns, utts, seconds))

    # Attribution (exclude utterances inside each speaker's enrollment spans)
    def in_enrollment(u, spk):
        return any(s <= u["end_ms"] / 1000 and e >= u["start_ms"] / 1000 for s, e in enrolled_spans.get(spk, []))

    engine_tally, owner_tally = Counter(), Counter()
    by_method = defaultdict(Counter)
    sweep_items = []
    hyp_by_speaker = defaultdict(list)
    for u in texts:
        spk, purity = majority_speaker(turns, u["start_ms"] / 1000, u["end_ms"] / 1000)
        if spk is None:
            engine_tally["no_reference_speech"] += 1
            continue
        hyp_by_speaker[spk].append(u["text"])
        if in_enrollment(u, spk):
            continue
        pid = u.get("person_id")
        verdict = "correct" if pid == spk else "unknown" if pid is None else "wrong"
        engine_tally[verdict] += 1
        how = (u.get("metadata") or {}).get("attribution") or "none"
        by_method[how][verdict] += 1
        owner_tally["correct" if stream_owner.get(str(u.get("primary_stream_id"))) == spk else "wrong"] += 1
        vec = embeddings.get(u["utterance_id"])
        if vec is not None and candidates and purity >= 0.8:
            scores = sorted(((float(np.mean(sorted(float(normalize(vec) @ normalize(r)) for r in c["embeddings"])[-2:])),
                              c["person_id"]) for c in candidates), reverse=True)
            sweep_items.append((spk, scores))
    n = sum(v for k, v in engine_tally.items() if k != "no_reference_speech") or 1
    report["attribution_engine"] = {k: round(engine_tally[k] / n, 3) for k in ("correct", "unknown", "wrong")}
    report["attribution_engine"]["n"] = n
    report["attribution_engine"]["no_reference_speech"] = engine_tally["no_reference_speech"]
    report["attribution_by_method"] = {k: dict(v) for k, v in by_method.items()}
    m = sum(owner_tally.values()) or 1
    report["attribution_phone_owner"] = {"correct": round(owner_tally["correct"] / m, 3), "n": m}

    sweep = {}
    for thr in (0.50, 0.55, 0.60, 0.65, 0.70, 0.75, 0.78):
        for margin in (0.05, 0.10):
            t = Counter()
            for spk, scores in sweep_items:
                best, who = scores[0]
                second = scores[1][0] if len(scores) > 1 else 0.0
                if best < thr or best - second < margin:
                    t["unknown"] += 1
                else:
                    t["correct" if who == spk else "wrong"] += 1
            k = sum(t.values()) or 1
            sweep[f"{thr:.2f}/{margin:.2f}"] = {x: round(t[x] / k, 3) for x in ("correct", "unknown", "wrong")}
    report["voiceprint_sweep_cos/margin"] = sweep
    impostor = [s for spk, scores in sweep_items for s, who in scores if who != spk]
    genuine = [s for spk, scores in sweep_items for s, who in scores if who == spk]
    if genuine and impostor:
        report["voiceprint_scores"] = {
            "genuine_p10_p50": [round(float(np.percentile(genuine, 10)), 3), round(float(np.percentile(genuine, 50)), 3)],
            "impostor_p50_p99": [round(float(np.percentile(impostor, 50)), 3), round(float(np.percentile(impostor, 99)), 3)],
            "n": len(sweep_items)}

    # WER per speaker over the same time span
    wer = {}
    tot_err = tot_ref = 0
    own_err = 0
    own_hyp = defaultdict(list)
    for u in texts:
        spk, _ = majority_speaker(turns, u["start_ms"] / 1000, u["end_ms"] / 1000)
        if spk and stream_owner.get(str(u.get("primary_stream_id"))) == spk:
            own_hyp[spk].append(u["text"])
    for spk in owners:
        ref_words = []
        for seg in refs.get(spk, []):
            if seg["start"] < seconds:
                ref_words += norm_words(seg["transcript"])
        hyp_words = [w for t in hyp_by_speaker.get(spk, []) for w in norm_words(t)]
        err = edit_distance(ref_words, hyp_words)
        wer[spk] = round(err / max(1, len(ref_words)), 3)
        tot_err += err
        tot_ref += len(ref_words)
        own_err += edit_distance(ref_words, [w for t in own_hyp.get(spk, []) for w in norm_words(t)])
    report["wer"] = {"overall": round(tot_err / max(1, tot_ref), 3), "per_speaker": wer, "ref_words": tot_ref,
                     # ASR quality alone: each speaker read only from their OWN phone (oracle routing)
                     "own_phone_oracle": round(own_err / max(1, tot_ref), 3)}
    report["loudest_phone"] = loudest_phone(phones, owners, turns, seconds)
    if dump_dir:
        dump_dir.mkdir(parents=True, exist_ok=True)
        (dump_dir / f"{phone_dir.parent.name}_{phone_dir.name}.json").write_text(json.dumps({
            "owners": owners, "seconds": seconds, "candidates": [c["person_id"] for c in candidates],
            "enrolled_spans": enrolled_spans, "evidence": captured}, ensure_ascii=False))
    return report


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("table", type=Path)
    ap.add_argument("tracks", type=Path)
    ap.add_argument("rttm_dir", type=Path)
    ap.add_argument("--meetings", nargs="+", required=True)
    ap.add_argument("--scenarios", nargs="+", default=["nominal", "messy"])
    ap.add_argument("--minutes", type=float, default=0)
    ap.add_argument("--output", type=Path)
    ap.add_argument("--dump-dir", type=Path, help="save every pre-fusion final for offline fusion replay")
    a = ap.parse_args()

    from types import SimpleNamespace

    from dungeonbot_worker.classification import Classifier

    config, asr, diar, embedding, vad_factory = build({})
    classifier = Classifier(config)
    engine = SimpleNamespace(config=config, asr=asr, diar=diar, embedding=embedding, vad_factory=vad_factory,
                             classifier=classifier)
    reports = []
    rng = np.random.default_rng(7)
    for meeting in a.meetings:
        turns = read_rttm(a.rttm_dir / f"{meeting}.rttm")
        refs = {}
        for js in (a.tracks / meeting).glob("*.json"):
            refs[js.stem] = json.loads(js.read_text())["segments"]
        for scenario in a.scenarios:
            report = {"meeting": meeting, "scenario": scenario,
                      **await run_scenario(engine, config, a.table / meeting / scenario, turns, refs, a.minutes, rng,
                                                 a.dump_dir)}
            print(json.dumps(report, ensure_ascii=False), flush=True)
            reports.append(report)
            if a.output:
                a.output.write_text(json.dumps(reports, indent=1, ensure_ascii=False))
    await classifier.close()


if __name__ == "__main__":
    asyncio.run(main())
