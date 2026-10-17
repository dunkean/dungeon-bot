import struct

import pytest
from dungeonbot_contracts import WorkerEvent
from dungeonbot_contracts.audio import AudioPacket, ClockSync, PacketTracker
from pydantic import ValidationError


def test_packet_roundtrip_sample_index():
    packet = AudioPacket(1234, 2**40, struct.pack("<320h", *range(320)))
    assert AudioPacket.decode(packet.encode()) == packet
    assert len(packet.encode()) == 18 + 640


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"DBOT",
        b"XXXX" + b"\0" * 660,
        b"DBOT" + bytes([2, 0]) + b"\0" * 652,
        b"DBOT" + bytes([1, 0]) + b"\0" * 651,
    ],
)
def test_malformed_audio(raw):
    with pytest.raises(ValueError):
        AudioPacket.decode(raw)


def test_dropped_packet_and_reordered_detection():
    tracker = PacketTracker()
    assert tracker.observe(AudioPacket(0, 0, b"\0" * 640)) == 0
    assert tracker.observe(AudioPacket(2, 640, b"\0" * 640)) == 320
    with pytest.raises(ValueError):
        tracker.observe(AudioPacket(2, 640, b"\0" * 640))
    with pytest.raises(ValueError):
        tracker.observe(AudioPacket(3, 0, b"\0" * 640))


def test_sequence_wrap():
    tracker = PacketTracker()
    tracker.observe(AudioPacket(2**32 - 1, 0, b"\0" * 640))
    assert tracker.observe(AudioPacket(0, 320, b"\0" * 640)) == 0


def test_clock_robust_low_rtt_alignment():
    clock = ClockSync()
    for delay in [10, 20, 500, 10, 10]:
        clock.observe(1000, 101000 + delay, 101000 + delay, 1000 + 2 * delay)
    assert clock.reliable
    assert clock.server_time(2000) == 102000
    assert clock.uncertainty_ms <= 20
    with pytest.raises(ValueError):
        clock.observe(1000, 1000, 1000, 999)


def test_clock_drift_is_bounded():
    clock = ClockSync()
    for _ in range(3):
        clock.observe(0, 1000, 1000, 20)
    before = clock.offset_ms
    for _ in range(12):
        previous = clock.offset_ms
        clock.observe(0, 1020, 1020, 20)
        assert abs(clock.offset_ms - previous) <= 2
    assert clock.offset_ms > before


def test_schema_rejects_reversed_times_and_missing_utterance():
    from uuid import uuid4

    with pytest.raises(ValidationError):
        WorkerEvent(session_id=uuid4(), idempotency_key="test:wrong:1", event_type="utterance.final")
    with pytest.raises(ValidationError):
        WorkerEvent(
            session_id=uuid4(),
            utterance_id=uuid4(),
            idempotency_key="test:wrong:2",
            event_type="utterance.final",
            start_ms=200,
            end_ms=100,
        )


def test_uvicorn_websocket_tickets_are_redacted_in_error_logs():
    import logging

    from dungeonbot_contracts.privacy import RedactSocketTickets

    record = logging.LogRecord(
        "uvicorn.error",
        logging.INFO,
        "test",
        0,
        "WebSocket %s [accepted]",
        ("/ws/v1/sessions/id/audio?ticket=private-test-value&after_seq=10",),
        None,
    )
    assert RedactSocketTickets().filter(record)
    assert "private-test-value" not in record.getMessage()
    assert "ticket=[REDACTED]&after_seq=10" in record.getMessage()


def test_sample_timeline_corrects_suspension_without_reusing_old_timebase():
    from dungeonbot_contracts.audio import AudioTimeline

    timeline = AudioTimeline(0, 1000)
    assert timeline.at(16000) == 2000
    update = timeline.update(16000, 7000)  # AudioContext stopped while server clock advanced.
    assert update["discontinuity"]
    assert timeline.at(16320) == 7020
    assert update["clock_delta_ms"] == 5000


def test_sample_timeline_follows_clock_drift_without_abrupt_reordering():
    from dungeonbot_contracts.audio import AudioTimeline

    timeline = AudioTimeline(0, 1000)
    # A device clock is 100ppm slow, observed independently through sync probes.
    for seconds in range(10, 181, 10):
        index = seconds * 16000
        previous_prediction = timeline.at(index)
        update = timeline.update(index, 1000 + seconds * 1000 * 1.0001)
        assert not update["discontinuity"]
        assert abs(timeline.at(index) - previous_prediction) <= 2.001
        assert timeline.at(index + 320) > timeline.at(index)
    assert abs(timeline.at(180 * 16000) - (1000 + 180000 * 1.0001)) < 2
    assert timeline.sample_period_ms > 1 / 16
    with pytest.raises(ValueError):
        timeline.update(100, 2000)
    with pytest.raises(ValueError):
        timeline.update(181 * 16000, float("nan"))


def test_clock_sync_tolerates_submillisecond_timer_quantization():
    clock = ClockSync()
    for index in range(3):
        clock.observe(1000.0 + index, 10_000.0 + index, 10_000.2 + index, 1000.1 + index)
    assert clock.reliable and clock.uncertainty_ms >= 0
