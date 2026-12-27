import asyncio
import math
import wave

import pytest
from benchmark_metrics import (
    best_assignment,
    diarization_errors,
    fusion_complete,
    latency_summary,
    text_errors,
)
from dungeonbot_contracts.audio import AudioPacket
from dungeonbot_worker.adapters.voice import match_speaker
from dungeonbot_worker.fusion import Fusion, correlation
from multimic_fixtures import corpus, evidence, identifier
from test_fusion import config
from test_worker_pipeline import engine, hello


def test_fusion_completeness_follows_the_pipeline():
    assert fusion_complete([3], 1, 3)
    assert not fusion_complete([2], 1, 3)  # legacy lost a microphone
    assert fusion_complete([2], 1, 3, transcribed=2) and fusion_complete([3], 1, 3, transcribed=2)
    assert not fusion_complete([1], 1, 3, transcribed=2)
    assert fusion_complete([1], 1, 1, transcribed=2)
    assert not fusion_complete([2, 2], 1, 3, transcribed=2)  # duplicate turn
    assert not fusion_complete([], 1, 3, transcribed=2)


@pytest.mark.parametrize("name", sorted(corpus()))
def test_ground_truth_multimic_component_scenarios(name):
    observations = corpus()[name]
    candidates = [{"person_id": identifier(f"speaker{i}"), "embeddings": [row["embedding"].tolist()]}
                  for i, row in enumerate([corpus()["ten_speakers_six_devices"][i] for i in range(10)])]
    fusion = Fusion(config())
    seen = {}
    for row in observations:
        reference = candidates if not row["ambiguous"] else [candidates[0], {"person_id": identifier("ambiguous-other"), "embeddings": [[1] + [0] * 9]}]
        person, _, _ = match_speaker(row["embedding"], reference, 0.78, 0.1)
        if row["ambiguous"]:
            assert person is None
        turn, _ = fusion.fuse(evidence(row, person))
        seen[row["turn_id"]] = turn.utterance_id
    assert len(set(seen.values())) == len({row["turn_id"] for row in observations})
    assert len(fusion.recent) == len({row["turn_id"] for row in observations})
    for turn_id in seen:
        expected = {identifier(row["stream_id"]) for row in observations if row["turn_id"] == turn_id}
        turn = next(turn for turn in fusion.recent if turn.utterance_id == seen[turn_id])
        assert {source["stream_id"] for source in turn.sources} == expected
    if name == "overlap_same_device":
        assert all(turn.overlap for turn in fusion.recent)


async def test_fixture_transport_hole_emits_explicit_pipeline_gap():
    pipeline = await engine()
    stream = await pipeline.open(hello())
    samples = corpus()["audio_hole"][0]["audio"]
    for offset in range(0, len(samples), 320):
        if 4800 <= offset < 6400:
            continue
        pcm = (samples[offset:offset + 320] * 32768).astype("<i2").tobytes()
        await stream.feed(AudioPacket(offset // 320, offset, pcm).encode())
    await stream.finish()
    await asyncio.gather(*pipeline.tasks)
    assert any(event["event_type"] == "audio.gap" and event["metadata"]["reason"] == "packet_loss" for event in pipeline.delivery.events)
    await pipeline.classifier.close()


def test_metrics_known_errors_and_label_permutation():
    result = text_errors("Je tente de crocheter.", "je tente de cocher")
    assert result["word_errors"] == 1 and result["wer"] == 0.25
    assert text_errors("", "extra")["wer"] is None
    assert latency_summary([1, 2, 3, 4, math.nan])["p95_ms"] == pytest.approx(3.85)
    reference = [{"speaker_id": "a", "start_ms": 0, "end_ms": 1000}, {"speaker_id": "b", "start_ms": 1000, "end_ms": 2000}]
    prediction = [{"speaker_id": "x", "start_ms": 0, "end_ms": 1000}, {"speaker_id": "y", "start_ms": 1000, "end_ms": 2000}]
    assert diarization_errors(reference, prediction)["der"] == 0
    assert diarization_errors(reference, prediction)["jer"] == 0


def test_overlap_metrics_count_missing_voice_and_false_alarm():
    gold = [{"speaker_id": "a", "start_ms": 0, "end_ms": 1000}, {"speaker_id": "b", "start_ms": 0, "end_ms": 1000}]
    prediction = [{"speaker_id": "x", "start_ms": 0, "end_ms": 1000}]
    metrics = diarization_errors(gold, prediction)
    assert metrics["der"] == 0.5 and metrics["jer"] == 0.5
    assert metrics["missed_speaker_ms"] == 1000
    assert diarization_errors(gold, [])["der"] == 1
    assert diarization_errors(gold[:1], [{**prediction[0], "end_ms": 2000}])["false_alarm_speaker_ms"] == 1000
    assert best_assignment([[1, 10], [5, 1]]) == [1, 0]


def test_generated_wavs_and_gold_are_explicitly_non_speech(tmp_path, monkeypatch):
    import json
    import sys

    from generate_multimic_fixtures import main
    monkeypatch.setattr(sys, "argv", ["generate", "--output", str(tmp_path)])
    main()
    for folder in tmp_path.iterdir():
        gold = json.loads((folder / "ground-truth.json").read_text())
        assert gold["source"] == "synthetic_non_speech_component_fixture" and not gold["inference"]
        for file in folder.glob("*.wav"):
            with wave.open(str(file)) as recording:
                assert recording.getnchannels() == 1 and recording.getframerate() == 16000


async def test_worker_prunes_completed_revision_state_but_keeps_active_and_late_fusion():
    from dungeonbot_worker.pipeline import Turn
    pipeline = await engine()
    stream = await pipeline.open(hello())
    current = Turn(identifier("active-turn"), 0, 0, 16000)
    stream.turns[0] = current
    for index in range(1000):
        pipeline.revisions[identifier(f"historical-{index}")] = 3
    pipeline.revisions[current.utterance_id] = 2
    closing = Turn(identifier("closing-turn"), 1, 0, 16000)
    stream.closing_turns[closing.utterance_id] = closing
    pipeline.revisions[closing.utterance_id] = 7
    observation = corpus()["one_voice_two_devices"][0]
    cached = evidence(observation, identifier("speaker0"))
    fusion = pipeline.fusions.setdefault(stream.session_id, Fusion(config()))
    fusion.fuse(cached)
    pipeline.revisions[cached.utterance_id] = 5
    cached.retained_at -= 3  # Late finalizations must survive the old 2s limit.
    pipeline.prune()
    assert pipeline.revisions == {current.utterance_id: 2, closing.utterance_id: 7, cached.utterance_id: 5}
    cached.retained_at -= 20
    await stream.abort()
    pipeline.prune()
    assert not pipeline.revisions and not pipeline.fusions
    await pipeline.classifier.close()


def test_same_waveform_with_sub_millisecond_anchor_shift_still_fuses():
    rows = corpus()["one_voice_two_devices"]
    first, second = evidence(rows[0], None), evidence(rows[1], None)
    second.start_ms += 0.35
    second.end_ms += 0.35
    assert correlation(first, second) > 0.9
    fusion = Fusion(config())
    fusion.fuse(first)
    canonical, superseded = fusion.fuse(second)
    assert superseded == second.utterance_id and len(canonical.sources) == 2


def test_annotation_evaluation_detects_false_dedupe_and_missing_overlap():
    from evaluate_benchmark import evaluate
    gold = {"utterances": [{"start_ms": 0, "end_ms": 1000, "text": "oui", "person_id": "alice", "category": "IN_CHARACTER", "overlap": True},
                           {"start_ms": 0, "end_ms": 1000, "text": "non", "person_id": "bob", "category": "OUT_OF_CHARACTER", "overlap": True}]}
    prediction = {"utterances": [{"start_ms": 0, "end_ms": 1000, "raw_text": "oui", "person_id": "alice", "category": "IN_CHARACTER", "overlap": False}]}
    result = evaluate(gold, prediction)
    assert result["false_dedupe_reference_pairs"] == 1 and result["missed_overlap_flags"] == 2
    assert result["identity"]["false_attributions"] == 1 and result["category_error_rate"] == 0.5
    assert result["wer"] == 0.5 and "diarization" in result["unmeasured"]


async def test_pruning_during_asr_finish_does_not_reset_the_final_revision():
    from dungeonbot_worker.adapters.base import ASRUpdate
    from dungeonbot_worker.pipeline import Turn
    pipeline = await engine()
    stream = await pipeline.open(hello())
    started, released = asyncio.Event(), asyncio.Event()
    turn = Turn(identifier("finishing-turn"), 0, 0, 320)
    turn.audio.extend(b"\x05\0" * 320)
    class FinishingASR:
        async def finish(self):
            started.set()
            await released.wait()
            await stream.callback(turn, ASRUpdate("synthetic fixture", True, "fixture"))
        async def close(self):
            pass
    turn.stream = FinishingASR()
    stream.turns[0] = turn
    pipeline.revisions[turn.utterance_id] = 21
    pending = asyncio.create_task(stream.finish_turn(0))
    await asyncio.wait_for(started.wait(), 2)
    pipeline.prune()
    released.set()
    await pending
    await asyncio.gather(*pipeline.tasks)
    final = next(event for event in pipeline.delivery.events if event["event_type"] == "utterance.final")
    assert final["revision"] == 22
    await stream.abort()
    await pipeline.classifier.close()


def test_evaluation_preserves_simultaneous_predictions_and_counts_insertions():
    from evaluate_benchmark import evaluate
    turns = [{"start_ms": 0, "end_ms": 1000, "text": text, "person_id": person} for text, person in [("oui", "alice"), ("non", "bob")]]
    extra = {"start_ms": 2000, "end_ms": 3000, "text": "extra"}
    result = evaluate({"utterances": turns}, {"utterances": turns + [extra]})
    assert result["false_dedupe_reference_pairs"] == 0
    assert result["identity"]["false_attributions"] == 0
    assert result["unmatched_prediction_turns"] == 1 and result["wer"] == 0.5
    with pytest.raises(ValueError, match="timestamps"):
        evaluate({"utterances": [{"start_ms": math.nan, "end_ms": 1000}]}, {})
    with pytest.raises(ValueError, match="start_ms"):
        diarization_errors([{"speaker_id": "a", "start_ms": 1000, "end_ms": 0}], [])


async def test_benchmark_replays_beyond_first_ledger_page():
    from urllib.parse import parse_qs, urlparse

    from benchmark import Replay
    replay = object.__new__(Replay)
    replay.session_id = identifier("paged-ledger")
    async def api(path):
        query = parse_qs(urlparse(path).query)
        cursor = int(query.get("after_seq", [0])[0])
        return [{"session_seq": number} for number in range(cursor + 1, min(cursor + 1000, 1002) + 1)]
    replay.api = api
    ledger = await replay.journal(1001)
    assert len(ledger) == 1001 and ledger[-1]["session_seq"] == 1001
    async def stalled(path):
        return [{"session_seq": 1}]
    replay.api = stalled
    with pytest.raises(RuntimeError, match="Incomplete journal"):
        await replay.journal(2)
