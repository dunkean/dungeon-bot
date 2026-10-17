import numpy as np
from dungeonbot_worker.speakers import AnonymousSpeakers


def test_two_distinct_embeddings_refine_a_reused_native_slot():
    tracker = AnonymousSpeakers()
    first, meta = tracker.assign(0, np.array([1.0, 0.0]))
    second, other = tracker.assign(0, np.array([0.0, 1.0]))
    repeat, _ = tracker.assign(1, np.array([0.01, 0.99]))
    assert (first, second, repeat) == (0, 1, 1)
    assert meta["native_speaker_id"] == other["native_speaker_id"] == "0"
    assert other["identity_claim"] is False


def test_ambiguous_voice_does_not_create_a_confident_new_person():
    tracker = AnonymousSpeakers()
    tracker.assign(0, np.array([1.0, 0.0]))
    label, meta = tracker.assign(0, np.array([0.7, np.sqrt(1 - 0.7**2)]))
    assert label == 0 and meta["needs_review"] is True
    assert len(tracker.centroids) == 1
    vector = tracker.centroids[0]
    tracker.clear()
    assert not tracker.centroids and not tracker.native and not vector.any()


def test_anonymous_cache_is_bounded_and_scoped_to_one_microphone():
    tracker = AnonymousSpeakers(maximum=2)
    tracker.assign(0, [1.0, 0.0, 0.0])
    tracker.assign(0, [0.0, 1.0, 0.0])
    _, meta = tracker.assign(0, [0.0, 0.0, 1.0])
    assert meta["needs_review"] and len(tracker.centroids) == 2
    assert AnonymousSpeakers().assign(0, [0.0, 1.0, 0.0])[0] == 0
