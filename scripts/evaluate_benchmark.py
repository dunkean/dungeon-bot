#!/usr/bin/env python3
"""Evaluate supplied gold/prediction annotations; never invent unavailable labels."""
import argparse
import json
import math
import os
from pathlib import Path

from benchmark_metrics import diarization_errors, text_errors


def overlap(reference, prediction):
    intersection = max(0, min(reference["end_ms"], prediction["end_ms"]) - max(reference["start_ms"], prediction["start_ms"]))
    return intersection / max(1, min(reference["end_ms"] - reference["start_ms"], prediction["end_ms"] - prediction["start_ms"]))


def evaluate(gold, prediction):
    expected = gold.get("utterances", [])
    actual = prediction.get("utterances", [])
    for row in expected + actual:
        if not all(isinstance(row.get(key), int | float) and math.isfinite(row[key]) for key in ("start_ms", "end_ms")):
            raise ValueError("Finite annotation timestamps required")
        if not 0 <= row["start_ms"] < row["end_ms"]:
            raise ValueError("Annotation requires 0 <= start_ms < end_ms")
    matches, use_counts = [], {}
    for reference in expected:
        # Resolve equal temporal matches toward an unused prediction. Otherwise
        # two correctly preserved simultaneous voices look like false dedupe.
        scored = [(overlap(reference, row), -use_counts.get(index, 0), -index, index) for index, row in enumerate(actual)]
        best = max(scored, default=(0, 0, 0, None))
        index = best[3] if best[0] >= 0.5 else None
        matches.append(index)
        if index is not None:
            use_counts[index] = use_counts.get(index, 0) + 1
    substitutions = characters = word_count = character_count = 0
    false_identity = unknown = known_expected = evaluated_identity = category_errors = category_count = 0
    missed_overlap_flags = 0
    for reference, index in zip(expected, matches, strict=True):
        row = actual[index] if index is not None else {}
        if "text" in reference:
            error = text_errors(reference["text"], row.get("raw_text", row.get("text", "")))
            substitutions += error["word_errors"]
            characters += error["character_errors"]
            word_count += error["reference_words"]
            character_count += error["reference_characters"]
        if "person_id" in reference:
            evaluated_identity += 1
            expected_person, actual_person = reference["person_id"], row.get("person_id")
            known_expected += expected_person is not None
            unknown += actual_person is None
            false_identity += actual_person is not None and actual_person != expected_person
        if reference.get("category") is not None:
            category_count += 1
            category_errors += row.get("category") != reference["category"]
        if reference.get("overlap") and not row.get("overlap"):
            missed_overlap_flags += 1
    # Extra predictions are insertions, not invisible improvements to WER/CER.
    for index, row in enumerate(actual):
        if index not in use_counts:
            error = text_errors("", row.get("raw_text", row.get("text", "")))
            substitutions += error["word_errors"]
            characters += error["character_errors"]
    diarization = {}
    for stream, segments in gold.get("diarization", {}).items():
        diarization[stream] = diarization_errors(segments, prediction.get("diarization", {}).get(stream, []))
    return {
        "matching": "max temporal overlap, at least 0.5 of shorter segment; ties prefer unused prediction, then input order",
        "reference_utterances": len(expected), "predicted_utterances": len(actual),
        "missing_reference_turns": sum(index is None for index in matches),
        "unmatched_prediction_turns": len(actual) - len(use_counts),
        "false_dedupe_reference_pairs": sum(count * (count - 1) // 2 for count in use_counts.values()),
        "missed_overlap_flags": missed_overlap_flags,
        "wer": substitutions / word_count if word_count else None,
        "cer": characters / character_count if character_count else None,
        "word_errors": substitutions, "reference_words": word_count,
        "character_errors": characters, "reference_characters": character_count,
        "identity": {"evaluated_turns": evaluated_identity, "false_attributions": false_identity,
                     "unknown_rate": unknown / evaluated_identity if evaluated_identity else None,
                     "known_reference_turns": known_expected},
        "category_error_rate": category_errors / category_count if category_count else None,
        "diarization_per_stream": diarization,
        "unmeasured": [name for name, present in [("speech", word_count), ("identity", evaluated_identity), ("category", category_count), ("diarization", diarization)] if not present],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gold", type=Path, required=True)
    parser.add_argument("--prediction", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    gold, prediction = json.loads(args.gold.read_text()), json.loads(args.prediction.read_text())
    report = evaluate(gold, prediction)
    args.report.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(args.report, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as file:
        json.dump(report, file, indent=2, ensure_ascii=False)
    print(json.dumps({"report": str(args.report), "reference_utterances": report["reference_utterances"], "unmeasured": report["unmeasured"]}))


if __name__ == "__main__":
    main()
