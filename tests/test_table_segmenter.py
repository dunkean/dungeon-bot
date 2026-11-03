"""Segmenter: tracks on the common timeline (overlaps, splits, min keep, anonymous), no audio."""
import numpy as np
from dungeonbot_contracts.table_tuning import TableTuning
from dungeonbot_worker.table.engine import _dedupe_words
from dungeonbot_worker.table.presence import ANON
from dungeonbot_worker.table.segmenter import Segmenter

PHONES = ["pa", "pb", "pc"]
SNR = {"A": np.array([30.0, 18.0, 12.0]), "B": np.array([14.0, 28.0, 20.0]), None: np.array([10.0, 22.0, 9.0])}


def tuning(**overrides):
    base = {"seg_min_speech_ms": 200, "seg_silence_ms": 500, "seg_pad_ms": 200, "seg_max_s": 12.0,
            "seg_split_search_ms": 2500, "seg_split_overlap_ms": 300, "seg_min_keep_ms": 300,
            "asr_streams": 2, "asr_alt_max_gap_db": 6.0}
    return TableTuning(**{**base, **overrides})


def run(seg, timeline, start=0):
    """timeline: list of sets of active keys per 20 ms slot -> all closed tracks."""
    closed, dropped = [], 0
    for k, keys in enumerate(timeline):
        active = {key: {None if key == ANON else key: 1.0} for key in keys}
        loud = [SNR.get(None if key == ANON else key) for key in keys]
        snr = np.max(loud, axis=0) if loud else np.zeros(3)
        levels = -60.0 + snr
        out = seg.push(start + k, active, levels, snr)
        closed += out.closed
        dropped += out.dropped
    out = seg.close_all()
    return closed + out.closed, dropped + out.dropped


def slots(ms):
    return int(ms // 20)


def test_single_track_with_phone_selection():
    seg = Segmenter(tuning(), PHONES)
    closed, _ = run(seg, [set()] * 10 + [{"A"}] * slots(2000) + [set()] * slots(1000))
    assert len(closed) == 1
    track = closed[0]
    assert track.person_id == "A" and not track.overlap and not track.split
    assert track.start_ms == 200 and track.end_ms == 2200
    assert track.audio_start_slot == track.start_slot - 10 and track.audio_end_slot == track.end_slot + 10
    assert track.best_stream_id == "pa"
    assert track.alt_stream_ids == []            # pb is 12 dB below: outside the 6 dB gap


def test_alternatives_within_gap_up_to_streams():
    seg = Segmenter(tuning(asr_streams=3, asr_alt_max_gap_db=15.0), PHONES)
    closed, _ = run(seg, [{"A"}] * slots(1000) + [set()] * slots(800))
    assert closed[0].best_stream_id == "pa" and closed[0].alt_stream_ids == ["pb"]
    seg = Segmenter(tuning(asr_streams=3, asr_alt_max_gap_db=20.0), PHONES)
    closed, _ = run(seg, [{"A"}] * slots(1000) + [set()] * slots(800))
    assert closed[0].alt_stream_ids == ["pb", "pc"]
    seg = Segmenter(tuning(asr_streams=1, asr_alt_max_gap_db=30.0), PHONES)
    closed, _ = run(seg, [{"A"}] * slots(1000) + [set()] * slots(800))
    assert closed[0].alt_stream_ids == []


def test_overlap_continuity_interjection():
    # A talks 4 s; B interjects 1 s in the middle: A's track is NOT cut, B gets its own overlapping track
    timeline = [{"A"}] * slots(1500) + [{"A", "B"}] * slots(1000) + [{"A"}] * slots(1500) + [set()] * slots(1000)
    # during an overlap the levels mix both voices: the presence model's expected relative levels
    # (given by the engine) rank the phones of a track that is entirely overlapped
    expected = {"A": {"pa": 0.0, "pb": -12.0, "pc": -18.0}, "B": {"pa": -14.0, "pb": 0.0, "pc": -8.0}}
    seg = Segmenter(tuning(), PHONES, expected.get)
    closed, _ = run(seg, timeline)
    by_person = {t.person_id: t for t in closed}
    assert set(by_person) == {"A", "B"} and len(closed) == 2
    a, b = by_person["A"], by_person["B"]
    assert a.start_ms == 0 and a.end_ms == 4000
    assert b.start_ms == 1500 and b.end_ms == 2500
    assert a.overlap and b.overlap
    assert a.track_id != b.track_id and a.utterance_id != b.utterance_id
    # A's best phone stays A's phone even though B was loud during the overlap
    assert a.best_stream_id == "pa" and b.best_stream_id == "pb"


def test_others_talking_do_not_close_a_track_on_short_pauses():
    # A pauses 400 ms (< seg_silence_ms) while B talks: one track for A
    timeline = [{"A"}] * slots(1000) + [{"B"}] * slots(400) + [{"A"}] * slots(1000) + [set()] * slots(1000)
    seg = Segmenter(tuning(), PHONES)
    closed, _ = run(seg, timeline)
    assert [t.person_id for t in closed].count("A") == 1


def test_silence_closes_after_seg_silence_ms():
    timeline = [{"A"}] * slots(1000) + [set()] * slots(600) + [{"A"}] * slots(1000) + [set()] * slots(1000)
    seg = Segmenter(tuning(seg_silence_ms=500), PHONES)
    closed, _ = run(seg, timeline)
    assert [t.person_id for t in closed] == ["A", "A"]


def test_min_speech_to_open_and_min_keep():
    seg = Segmenter(tuning(seg_min_speech_ms=200, seg_min_keep_ms=300), PHONES)
    # 120 ms click: never opened
    closed, dropped = run(seg, [{"A"}] * slots(120) + [set()] * slots(800))
    assert closed == [] and dropped == 0
    # 240 ms: opened, but shorter than seg_min_keep_ms -> dropped
    closed, dropped = run(seg, [{"A"}] * slots(240) + [set()] * slots(800), start=1000)
    assert closed == [] and dropped == 1
    # 400 ms kept
    closed, _ = run(seg, [{"A"}] * slots(400) + [set()] * slots(800), start=2000)
    assert len(closed) == 1


def test_split_at_lowest_energy_with_shared_overlap():
    t = tuning(seg_max_s=5.0, seg_split_search_ms=2000, seg_split_overlap_ms=300)
    seg = Segmenter(t, PHONES)
    closed = []
    total = slots(8000)
    dip = slots(4200)
    for k in range(total + slots(1000)):
        speaking = k < total
        snr = np.array([30.0, 18.0, 12.0]) if speaking else np.zeros(3)
        if k == dip:
            snr = np.array([3.0, 2.0, 1.0])       # the best pause on the best phone
        active = {"A": {"A": 1.0}} if speaking else {}
        closed += seg.push(k, active, -60.0 + snr, snr).closed
    closed += seg.close_all().closed
    assert len(closed) == 2
    first, second = closed
    assert first.track_id == second.track_id and first.utterance_id != second.utterance_id
    assert first.part == 1 and not first.last_part and second.part == 2 and second.last_part
    assert first.end_slot == dip                  # cut exactly at the energy minimum
    shared = slots(300)
    assert second.start_slot == dip - shared and second.shared_slots == shared
    assert second.start_ms + second.shared_slots * 20 == first.end_ms   # published intervals do not overlap
    assert first.audio_end_slot == first.end_slot  # no pad at a split
    assert second.audio_start_slot == second.start_slot


def test_split_word_dedupe():
    words = [(0.0, 0.1, " et", 0.9), (0.12, 0.28, " donc", 0.9), (0.31, 0.6, " on", 0.9), (0.6, 0.9, " entre", 0.9)]
    assert _dedupe_words(words, 0.3) == "on entre"
    assert _dedupe_words(words, 0.0) == "et donc on entre"
    assert _dedupe_words(None, 0.3) is None


def test_anonymous_track_when_nobody_explains():
    seg = Segmenter(tuning(seg_anonymous=True), PHONES)
    closed, _ = run(seg, [{ANON}] * slots(1000) + [set()] * slots(800))
    assert len(closed) == 1 and closed[0].person_id is None
    assert closed[0].best_stream_id == "pb"      # loudest phone
    seg = Segmenter(tuning(seg_anonymous=False), PHONES)
    closed, _ = run(seg, [{ANON}] * slots(1000) + [set()] * slots(800))
    assert closed == []


def test_anonymous_frames_join_the_open_track_of_their_likely_speaker():
    seg = Segmenter(tuning(), PHONES)
    closed = []
    for k in range(slots(800)):
        closed += seg.push(k, {"A": {"A": 1.0}}, -30.0 + np.zeros(3), SNR["A"]).closed
    # unexplained speech that presence still finds most likely to be A: same track
    for k in range(slots(800), slots(1400)):
        closed += seg.push(k, {ANON: {"A": 0.5, "B": 0.2, None: 0.3}}, -30.0 + np.zeros(3), SNR["A"]).closed
    closed += seg.close_all().closed
    assert len(closed) == 1 and closed[0].person_id == "A" and closed[0].end_ms == 1400


def test_lagging_phone_missing_values_are_not_candidates():
    seg = Segmenter(tuning(), PHONES)
    closed = []
    for k in range(slots(1000)):
        snr = np.array([30.0, 28.0, np.nan])     # pc lagging: no values
        closed += seg.push(k, {"A": {"A": 1.0}}, -60.0 + snr, snr).closed
    closed += seg.close_all().closed
    assert [p.stream_id for p in closed[0].phones] == ["pa", "pb"]


def test_phone_set_change_keeps_open_tracks():
    seg = Segmenter(tuning(), PHONES)
    for k in range(slots(500)):
        seg.push(k, {"A": {"A": 1.0}}, -30.0 + np.zeros(3), SNR["A"])
    seg.set_phones(["pa", "pb", "pc", "pd"])
    for k in range(slots(500), slots(1000)):
        seg.push(k, {"A": {"A": 1.0}}, -30.0 + np.zeros(4), np.array([30.0, 18.0, 12.0, 25.0]))
    closed = seg.close_all().closed
    assert len(closed) == 1 and closed[0].best_stream_id == "pa"
