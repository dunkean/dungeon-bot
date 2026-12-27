"""Benchmark metrics; no inference, no claims about unannotated human data."""
import math
import re
from statistics import mean


def percentile(values, fraction):
    values = sorted(value for value in values if math.isfinite(value))
    if not values:
        return None
    position = (len(values) - 1) * fraction
    lower, upper = math.floor(position), math.ceil(position)
    return values[lower] + (values[upper] - values[lower]) * (position - lower)


def latency_summary(values):
    values = [value for value in values if math.isfinite(value)]
    return {"count": len(values), "p50_ms": percentile(values, 0.5), "p95_ms": percentile(values, 0.95), "max_ms": max(values) if values else None}


def fusion_complete(source_counts, repeats, streams, transcribed=None):
    """One canonical turn per repeat, each holding every microphone the pipeline had to keep.

    The legacy pipeline keeps them all. The table pipeline transcribes only the best phones
    (asr_streams): a final holds those, plus the phone of an earlier partial when it differs.
    """
    minimum = streams if transcribed is None else min(streams, transcribed)
    return len(source_counts) == repeats and all(minimum <= count <= streams for count in source_counts)


def edit_distance(reference, prediction):
    previous = list(range(len(prediction) + 1))
    for i, expected in enumerate(reference, 1):
        current = [i]
        for j, actual in enumerate(prediction, 1):
            current.append(min(current[-1] + 1, previous[j] + 1, previous[j - 1] + (actual != expected)))
        previous = current
    return previous[-1]


def text_errors(reference, prediction):
    def normalize(text):
        return " ".join(re.findall(r"[^\W_]+", text.casefold()))
    expected, actual = normalize(reference), normalize(prediction)
    words, characters = expected.split(), list(expected)
    word_errors = edit_distance(words, actual.split())
    char_errors = edit_distance(characters, list(actual))
    return {"word_errors": word_errors, "reference_words": len(words), "wer": word_errors / len(words) if words else None,
            "character_errors": char_errors, "reference_characters": len(characters), "cer": char_errors / len(characters) if characters else None,
            "normalization": "Unicode words, casefold, punctuation excluded"}


def diarization_errors(reference, prediction, frame_ms=10):
    """Frame-sampled DER/JER with overlaps, no collar, optimal label permutation.

    Run separately per microphone for local speaker labels. Up to 12 labels per
    input; exact assignment uses DP, so no extra scipy dependency in the VM env.
    """
    if not reference:
        return {"der": None, "jer": None, "reason": "no_reference"}
    if not isinstance(frame_ms, int) or frame_ms <= 0:
        raise ValueError("Positive integer frame interval required")
    for row in reference + prediction:
        if not isinstance(row.get("speaker_id"), str) or not row["speaker_id"]:
            raise ValueError("Non-empty speaker label required")
        if not all(isinstance(row.get(key), int | float) and math.isfinite(row[key]) for key in ("start_ms", "end_ms")):
            raise ValueError("Finite diarization timestamps required")
        if not 0 <= row["start_ms"] < row["end_ms"]:
            raise ValueError("Diarization requires 0 <= start_ms < end_ms")
    labels = sorted({row["speaker_id"] for row in reference})
    hypotheses = sorted({row["speaker_id"] for row in prediction})
    size = max(len(labels), len(hypotheses))
    if size > 12:
        raise ValueError("Evaluate local diarization separately per microphone (max 12 labels)")
    end = max(row["end_ms"] for row in reference + prediction)
    if end / frame_ms > 1_000_000:
        raise ValueError("Split long annotations before evaluation")
    frames = []
    intersections = [[0] * size for _ in range(size)]
    expected_duration, actual_duration = {}, {}
    for stamp in range(0, math.ceil(end), frame_ms):
        midpoint = stamp + frame_ms / 2
        expected = {row["speaker_id"] for row in reference if row["start_ms"] <= midpoint < row["end_ms"]}
        actual = {row["speaker_id"] for row in prediction if row["start_ms"] <= midpoint < row["end_ms"]}
        frames.append((expected, actual))
        for speaker in expected:
            expected_duration[speaker] = expected_duration.get(speaker, 0) + 1
        for speaker in actual:
            actual_duration[speaker] = actual_duration.get(speaker, 0) + 1
        for speaker in expected:
            for hypothesis in actual:
                intersections[labels.index(speaker)][hypotheses.index(hypothesis)] += 1
    # Maximize overlap with a one-to-one assignment, padding with dummy labels.
    assignment = best_assignment(intersections)
    mapping = {hypotheses[column]: labels[row] for row, column in enumerate(assignment) if row < len(labels) and column < len(hypotheses)}
    missed = false_alarm = confusion = denominator = 0
    for expected, actual in frames:
        matched = {mapping.get(speaker, "__unmatched__" + speaker) for speaker in actual}
        missed += max(0, len(expected) - len(actual))
        false_alarm += max(0, len(actual) - len(expected))
        confusion += min(len(expected), len(actual)) - len(expected & matched)
        denominator += len(expected)
    # JER optimizes Jaccard similarity independently, unlike duration-weighted DER.
    jaccard = [[0.0] * size for _ in range(size)]
    for row, speaker in enumerate(labels):
        for column, hypothesis in enumerate(hypotheses):
            intersection = intersections[row][column]
            union = expected_duration.get(speaker, 0) + actual_duration.get(hypothesis, 0) - intersection
            jaccard[row][column] = intersection / union if union else 0
    jer_assignment = best_assignment(jaccard)
    return {"der": (missed + false_alarm + confusion) / denominator if denominator else None,
            "jer": mean(1 - jaccard[row][jer_assignment[row]] for row in range(len(labels))),
            "missed_speaker_ms": missed * frame_ms, "false_alarm_speaker_ms": false_alarm * frame_ms,
            "confusion_speaker_ms": confusion * frame_ms, "reference_speaker_ms": denominator * frame_ms,
            "frame_ms": frame_ms, "collar_ms": 0, "overlap_scored": True, "label_mapping": mapping,
            "scoring": "frame_sampled_not_md_eval_exact"}


def best_assignment(matrix):
    size = len(matrix)
    states = {0: (0, [])}
    for row in range(size):
        following = {}
        for mask, (score, assignment) in states.items():
            for column in range(size):
                if mask & (1 << column):
                    continue
                updated = mask | (1 << column)
                candidate = (score + matrix[row][column], assignment + [column])
                if updated not in following or candidate[0] > following[updated][0]:
                    following[updated] = candidate
        states = following
    return states[(1 << size) - 1][1]
