#!/usr/bin/env python3
"""Offline replay of the multi-phone Fusion on finals captured by eval_table.py --dump-dir.

ASR/diarization/embeddings run once on GPU (eval_table.py); this script then replays only the
fusion stage on CPU in seconds, so fusion rules and thresholds can be iterated quickly. The
metrics are the same as eval_table.py (duplicates, coverage, WER on the surviving transcript).

Usage (repo root, GPU worker venv):
  services/gpu-worker/.venv/bin/python scripts/replay_fusion.py ~/dbeval/dump ~/dbeval/tracks \
      ~/dbeval/summre [--set fusion_min_text_similarity=0.5 ...]
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
for extra in ("services/gpu-worker", "packages/contracts", "scripts"):
    sys.path.insert(0, str(ROOT / extra))

from eval_table import coverage_metrics, edit_distance, majority_speaker, norm_words, read_rttm  # noqa: E402


def evidence_from(row, cls=None):
    from dungeonbot_worker.fusion import TurnEvidence

    TurnEvidence = cls or TurnEvidence  # noqa: N806

    # Synthetic audio with the captured level: only the level feature is used by the fusion.
    amplitude = 10 ** (row["level_db"] / 20)
    samples = max(1, int((row["end_ms"] - row["start_ms"]) * 16))
    audio = np.full(samples, amplitude, dtype=np.float32)
    turn = TurnEvidence(
        row["utterance_id"], row["stream_id"], row["start_ms"], row["end_ms"], row["text"], row["model_id"],
        audio, None if row["embedding"] is None else np.array(row["embedding"], dtype=np.float32),
        row["person_id"], row["speaker_confidence"], dict(row["quality"]),
        [dict(s, speaker_confidence=row["speaker_confidence"], is_primary=True) for s in row["sources"]],
        row["overlap"], attribution="voiceprint" if row["person_id"] else None,
    )
    return turn


def replay(dump, config, fusion_cls=None):
    from dungeonbot_worker.fusion import Fusion

    fusion = (fusion_cls or Fusion)(config)
    fusion.prune = lambda: None  # offline: wall-clock retention is meaningless
    evidence_cls = sys.modules[(fusion_cls or Fusion).__module__].TurnEvidence
    finals, superseded = {}, set()
    for row in dump["evidence"]:
        canonical, gone = fusion.fuse(evidence_from(row, evidence_cls))
        for extra in getattr(fusion, "absorbed", []) or []:
            superseded.add(extra)
        finals[canonical.utterance_id] = {
            "utterance_id": canonical.utterance_id, "start_ms": canonical.start_ms, "end_ms": canonical.end_ms,
            "text": canonical.text, "person_id": canonical.person_id, "primary_stream_id": canonical.stream_id,
            "model_id": canonical.model_id, "overlap": canonical.overlap,
            "metadata": {"attribution": canonical.attribution} if canonical.attribution else {},
        }
        if gone:
            superseded.add(gone)
    utts = sorted((u for uid, u in finals.items() if uid not in superseded), key=lambda u: u["start_ms"])
    return utts, len(superseded)


def score(utts, turns, refs, owners, seconds):
    texts = [u for u in utts if u["text"].strip()]
    out = {"surviving": len(utts), "with_text": len(texts), "empty": len(utts) - len(texts)}
    out.update(coverage_metrics(turns, utts, seconds))
    hyp = defaultdict(list)
    attr = defaultdict(int)
    for u in texts:
        spk, _ = majority_speaker(turns, u["start_ms"] / 1000, u["end_ms"] / 1000)
        if spk:
            hyp[spk].append(u["text"])
            pid = u.get("person_id")
            attr["correct" if pid == spk else "unknown" if pid is None else "wrong"] += 1
    err = tot = 0
    for spk in owners:
        ref = [w for seg in refs.get(spk, []) if seg["start"] < seconds for w in norm_words(seg["transcript"])]
        err += edit_distance(ref, [w for t in hyp.get(spk, []) for w in norm_words(t)])
        tot += len(ref)
    out["wer"] = round(err / max(1, tot), 3)
    out["attribution"] = dict(attr)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dump", type=Path)
    ap.add_argument("tracks", type=Path)
    ap.add_argument("rttm_dir", type=Path)
    ap.add_argument("--set", nargs="*", default=[], help="config overrides key=value")
    ap.add_argument("--fusion-module", type=Path, help="alternative fusion.py to compare (e.g. a git HEAD copy)")
    a = ap.parse_args()
    fusion_cls = None
    if a.fusion_module:
        import importlib.util

        spec = importlib.util.spec_from_file_location("dungeonbot_worker.fusion_alt", a.fusion_module,
                                                      submodule_search_locations=None)
        module = importlib.util.module_from_spec(spec)
        module.__package__ = "dungeonbot_worker"
        spec.loader.exec_module(module)
        fusion_cls = module.Fusion

    from dungeonbot_worker.config import WorkerSettings

    overrides = {}
    for item in a.set:
        k, v = item.split("=", 1)
        overrides[k] = json.loads(v) if v[:1] in "0123456789-[{tf" else v
    config = WorkerSettings(app_mode="test", asr_backend="mock", diar_backend="mock", embedding_backend="mock",
                            llm_provider="disabled", **overrides)
    totals = defaultdict(list)
    for path in sorted(a.dump.glob("*.json")):
        dump = json.loads(path.read_text())
        meeting = path.stem.rsplit("_", 1)[0]
        turns = read_rttm(a.rttm_dir / f"{meeting}.rttm")
        seconds = dump["seconds"]
        turns = [(s, min(e, seconds), k) for s, e, k in turns if s < seconds]
        refs = {js.stem: json.loads(js.read_text())["segments"] for js in (a.tracks / meeting).glob("*.json")}
        utts, merged = replay(dump, config, fusion_cls)
        res = score(utts, turns, refs, dump["owners"], seconds)
        res["merged"] = merged
        print(path.stem, json.dumps(res, ensure_ascii=False))
        for k in ("duplicate_time_share", "wer", "speech_coverage"):
            totals[k].append(res[k])
        totals["empty"].append(res["empty"])
    print("MEAN", json.dumps({k: round(float(np.mean(v)), 3) for k, v in totals.items()}))


if __name__ == "__main__":
    main()
