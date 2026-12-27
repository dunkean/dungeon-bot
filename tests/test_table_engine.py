"""End-to-end tests of TableSession with fakes (scheduler, embedding, emit): no model, no GPU."""
import asyncio
from uuid import uuid4

import numpy as np
import pytest
from dungeonbot_contracts import WorkerEvent
from dungeonbot_contracts.table_tuning import TableTuning
from dungeonbot_worker.table.engine import TableDeps, TableSession
from dungeonbot_worker.table.scheduler import ASRDropped, ASRResult
from dungeonbot_worker.table.types import CurationResult

FS = 16000
FRAME = 320


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeScheduler:
    """Canned ASRResult per job: text = 'mot1 mot2 ...' with word timestamps; records the jobs."""

    def __init__(self, text="bonjour à tous les amis", avg_logprob=-0.3, drop_labels=()):
        self.jobs = []
        self.text, self.avg_logprob, self.drop_labels = text, avg_logprob, set(drop_labels)
        self.cancelled = []
        self.shed_calls = 0

    async def submit(self, job):
        self.jobs.append(job)
        await asyncio.sleep(0)
        if job.label in self.drop_labels:
            raise ASRDropped("shed")
        duration = len(job.audio) / FS
        tokens = self.text.split()
        step = duration / len(tokens)
        words = [(i * step, (i + 1) * step, " " + t, 0.9) for i, t in enumerate(tokens)] if job.word_timestamps else None
        return ASRResult(self.text, [(0.0, duration, self.text, self.avg_logprob, 0.01)], words, self.avg_logprob,
                         0.01, "fr", None, "fake-asr", 5.0, 20.0, duration)

    def backlog_ms(self, session_id=None):
        return 0.0

    def shed(self, *, max_backlog_ms):
        self.shed_calls += 1
        return 0

    def cancel_session(self, session_id):
        self.cancelled.append(session_id)

    def metrics(self):
        return {"model": "fake", "queued": 0, "running": 0, "backlog_ms": 0}

    def gpu(self):
        return None


class FakeEmbedding:
    model_id = "fake-embedding"

    def __init__(self, vector=None):
        self.vector = np.array(vector if vector is not None else [1.0, 0.0, 0.0], dtype=np.float32)
        self.calls = 0

    def extract(self, audio):
        self.calls += 1
        return self.vector


class Harness:
    def __init__(self, tuning=None, *, scheduler=None, embedding=None, batcher=True):
        self.session_id = str(uuid4())
        self.events = []
        self.revisions = {}
        self.clock = FakeClock()
        self.scheduler = scheduler or FakeScheduler()
        self.items = []
        self.batcher = None
        self.batcher_enabled = batcher
        deps = TableDeps(config=None, embedding=embedding or FakeEmbedding(), vad_factory=lambda: None,
                         scheduler=self.scheduler, emit=self.emit, next_revision_peek=self.peek,
                         curation_factory=self.make_batcher, classify_fallback=self.fallback, clock=self.clock)
        self.tuning = tuning or TableTuning(vad_mode="energy", asr_partials_ms=0)
        self.session = TableSession(self.session_id, self.tuning, deps)

    def make_batcher(self, session):
        if not self.batcher_enabled:
            return None
        outer = self

        class Batcher:
            def __init__(self):
                self.forgotten = False

            def add(self, item):
                outer.items.append(item)

            def update_tuning(self, tuning):
                pass

            def update_context(self, **_):
                pass

            async def start(self):
                pass

            async def flush(self):
                pass

            async def close(self):
                pass

            def forget(self):
                self.forgotten = True

            def metrics(self):
                return {"mode": "batch", "pending": len(outer.items)}

        self.batcher = Batcher()
        return self.batcher

    async def fallback(self, item):
        self.items.append(item)
        return CurationResult.fallback(item)

    def peek(self, utterance_id):
        return self.revisions.get(utterance_id, 0)

    async def emit(self, event_type, utterance_id, values):
        revision = 1
        if utterance_id:
            revision = self.revisions.get(utterance_id, 0) + 1
            self.revisions[utterance_id] = revision
        data = {"schema_version": 1, "session_id": self.session_id, "event_type": event_type,
                "utterance_id": utterance_id, "revision": revision,
                "idempotency_key": f"worker:{self.session_id}:{utterance_id or uuid4()}:{revision}:{event_type}",
                **values}
        # every emitted event must satisfy the cross-service contract
        self.events.append(WorkerEvent.model_validate(data).model_dump(mode="json"))

    def of(self, kind):
        return [e for e in self.events if e["event_type"] == kind]


def tone(seconds, amplitude, freq=220.0, seed=0, rate=3.0):
    """Voiced-like signal: a tone with a syllabic envelope (levels move like speech, not a steady hum)."""
    t = np.arange(int(seconds * FS)) / FS
    rng = np.random.default_rng(seed)
    envelope = 0.15 + 0.85 * np.abs(np.sin(np.pi * rate * t))
    return amplitude * envelope * np.sin(2 * np.pi * freq * t) + rng.normal(0, 2e-4, len(t))


def noise(seconds, seed=0):
    return np.random.default_rng(seed).normal(0, 2e-4, int(seconds * FS))


def feed(session, clock, streams, start_ms=0.0):
    """streams: {stream_id: float32 audio}, all aligned; 20 ms packets, interleaved like live capture."""
    length = min(len(a) for a in streams.values())
    for offset in range(0, length - FRAME + 1, FRAME):
        for sid, audio in streams.items():
            pcm = np.clip(audio[offset:offset + FRAME] * 32768, -32768, 32767).astype("<i2").tobytes()
            session.ingest(sid, offset, start_ms + offset / 16, pcm)
        clock.t += 0.02
        if (offset // FRAME) % 5 == 4:
            session.pump()


def scenario(gains_db, speech, seconds=None):
    """gains_db: {phone: dB of the speaker on that phone}; speech: (start_s, end_s) of one speaker."""
    start, end = speech
    total = seconds or end + 2.0
    out = {}
    for i, (sid, g) in enumerate(gains_db.items()):
        audio = noise(total, seed=i)
        segment = tone(end - start, 0.1 * 10 ** (g / 20), seed=10 + i)
        a = int(start * FS)
        audio[a:a + len(segment)] += segment
        out[sid] = audio
    return out


def setup_table(h, owners):
    for sid, owner in owners.items():
        h.session.add_phone(sid, owner)
    people = [o for o in owners.values() if o]
    h.session.set_people(roster=[{"person_id": p, "name": f"Joueur {i}", "character": None, "role": "player"}
                                 for i, p in enumerate(people)], candidates=[], dictionary=["Astral"],
                         remote_opt_in=False)


@pytest.fixture
def ids():
    return [str(uuid4()) for _ in range(3)], [str(uuid4()) for _ in range(3)]


async def test_single_speaker_end_to_end(ids):
    phones, people = ids
    h = Harness()
    setup_table(h, dict(zip(phones, people, strict=True)))
    feed(h.session, h.clock, scenario({phones[0]: 0.0, phones[1]: -9.0, phones[2]: -12.0}, (3.0, 5.0)))
    await h.session.flush()
    finals = h.of("utterance.final")
    assert len(finals) == 1
    final = finals[0]
    assert final["person_id"] == people[0]
    assert final["primary_stream_id"] == phones[0]
    assert final["metadata"]["pipeline"] == "table"
    assert final["metadata"]["alternatives"] and final["metadata"]["speakers"]
    assert 2800 <= final["start_ms"] <= 3200 and 4800 <= final["end_ms"] <= 5300
    assert [s["is_primary"] for s in final["sources"]].count(True) == 1
    assert h.of("speaker.identified") or h.of("speaker.uncertain")
    # one final job on the best phone, the -9 dB phone is outside asr_alt_max_gap_db (6 dB)
    assert [j.label for j in h.scheduler.jobs] == ["final"]
    assert len(h.items) == 1 and h.items[0].source_revision == 1
    assert h.items[0].final_values["text"] == final["text"]


@pytest.mark.parametrize("gains", [(0.0, -2.0, -12.0), (-2.0, 0.0, -12.0)])
async def test_two_phones_of_one_person_make_one_utterance_attributed_to_them(ids, gains):
    """The owner's PC and phone both hear the sentence, whichever is closer: it stays one line."""
    phones, people = ids
    h = Harness(TableTuning(vad_mode="energy", asr_partials_ms=0, asr_streams=2, asr_alt_max_gap_db=6.0))
    for stream, owner in ((phones[0], people[0]), (phones[1], people[0]), (phones[2], people[1])):
        h.session.add_phone(stream, owner)
    h.session.set_people(roster=[{"person_id": p, "name": p, "character": None, "role": "player"} for p in people[:2]],
                         candidates=[], dictionary=[], remote_opt_in=False)
    feed(h.session, h.clock, scenario(dict(zip(phones, gains, strict=True)), (3.0, 5.0)))
    await h.session.flush()
    finals = h.of("utterance.final")
    assert len(finals) == 1
    assert finals[0]["person_id"] == people[0]
    assert finals[0]["primary_stream_id"] in phones[:2]
    assert {s["stream_id"] for s in finals[0]["sources"]} == set(phones[:2])
    assert [phone["owner_person_id"] for phone in h.session.status()["phones"]].count(people[0]) == 2


@pytest.mark.parametrize("leave", ["mute", "disconnect"])
async def test_a_reply_is_finalized_when_the_last_phone_stops_mid_sentence(ids, leave):
    """Muting while talking, or pausing the game, must not leave the reply partial until someone streams."""
    phones, people = ids
    h = Harness()
    setup_table(h, {phones[0]: people[0], phones[1]: people[1]})
    feed(h.session, h.clock, scenario({phones[0]: 0.0, phones[1]: -9.0}, (3.0, 6.0), seconds=6.0))
    assert h.session.segmenter.open_tracks()

    def stop(stream):
        if leave == "mute":
            h.session.set_phone_muted(stream, True)
        else:
            h.session.remove_phone(stream)

    async def tick(seconds):
        h.clock.t += seconds
        h.session.pump()
        for _ in range(20):
            await asyncio.sleep(0)

    stop(phones[0])
    stop(phones[1])
    await tick(0.05)
    assert not h.of("utterance.final")  # a very short interruption does not cut the reply
    await tick(h.tuning.seg_silence_ms / 1000)
    finals = h.of("utterance.final")
    assert len(finals) == 1 and finals[0]["person_id"] == people[0]
    assert 2800 <= finals[0]["start_ms"] <= 3200 and 5500 <= finals[0]["end_ms"] <= 6100
    assert not h.session.segmenter.tracks
    await tick(1.0)
    assert len(h.of("utterance.final")) == 1


async def test_alternative_phone_within_gap(ids):
    phones, people = ids
    h = Harness(TableTuning(vad_mode="energy", asr_partials_ms=0, asr_streams=2, asr_alt_max_gap_db=6.0))
    setup_table(h, dict(zip(phones, people, strict=True)))
    feed(h.session, h.clock, scenario({phones[0]: 0.0, phones[1]: -3.0, phones[2]: -15.0}, (3.0, 5.0)))
    await h.session.flush()
    labels = sorted(j.label for j in h.scheduler.jobs)
    assert labels == ["alt", "final"]
    final = h.of("utterance.final")[0]
    assert {s["stream_id"] for s in final["sources"]} == {phones[0], phones[1]}


async def test_publish_curation_revision_guard(ids):
    phones, people = ids
    h = Harness()
    setup_table(h, dict(zip(phones, people, strict=True)))
    feed(h.session, h.clock, scenario({phones[0]: 0.0, phones[1]: -9.0, phones[2]: -12.0}, (3.0, 5.0)))
    await h.session.flush()
    item = h.items[0]
    result = CurationResult(item.utterance_id, item.source_revision, "Bonjour à tous, les amis.", "OUT_OF_CHARACTER",
                            0.9, False, item.person_id, False, False, "fake-llm", ["ponctuation"])
    await h.session.publish_curation(result)
    classified = h.of("utterance.classification")
    assert len(classified) == 1
    event = classified[0]
    assert event["interpretation"]["clean_text"] == "Bonjour à tous, les amis."
    assert event["metadata"]["curation"]["model"] == "fake-llm"
    assert event["metadata"]["alternatives"]          # final metadata kept
    assert event["text"] == item.text
    # the utterance moved on (revision 2 is the classification itself): a stale result is ignored
    await h.session.publish_curation(result)
    assert len(h.of("utterance.classification")) == 1


async def test_curation_speaker_change_only_among_candidates(ids):
    phones, people = ids
    h = Harness()
    setup_table(h, dict(zip(phones, people, strict=True)))
    feed(h.session, h.clock, scenario({phones[0]: 0.0, phones[1]: -9.0, phones[2]: -12.0}, (3.0, 5.0)))
    await h.session.flush()
    item = h.items[0]
    outsider = str(uuid4())
    result = CurationResult(item.utterance_id, item.source_revision, item.text, "IN_CHARACTER", 0.8, False,
                            outsider, True, True, "fake-llm")
    await h.session.publish_curation(result)
    event = h.of("utterance.classification")[0]
    assert event["person_id"] == item.person_id          # unknown candidate: unchanged
    assert event["metadata"]["curation"]["discard"] is True
    assert event["metadata"]["curation"]["speaker_changed"] is False


async def test_fallback_when_no_batcher(ids):
    phones, people = ids
    h = Harness(batcher=False)
    setup_table(h, dict(zip(phones, people, strict=True)))
    feed(h.session, h.clock, scenario({phones[0]: 0.0, phones[1]: -9.0, phones[2]: -12.0}, (3.0, 5.0)))
    await h.session.flush()
    classified = h.of("utterance.classification")
    assert len(classified) == 1
    assert classified[0]["interpretation"]["needs_review"] is True


async def test_erase_purges_state_and_blocks_events(ids):
    phones, people = ids
    h = Harness(TableTuning(vad_mode="energy", asr_partials_ms=0, debug_trace=True))
    setup_table(h, dict(zip(phones, people, strict=True)))
    await h.session.start()  # creates the batcher and the tick task
    feed(h.session, h.clock, scenario({phones[0]: 0.0, phones[1]: -9.0, phones[2]: -12.0}, (3.0, 6.0), seconds=6.0))
    assert h.session.segmenter.open_tracks()
    count = len(h.events)
    await h.session.close(erase=True)
    assert h.scheduler.cancelled == [h.session_id]
    assert h.batcher.forgotten
    assert not h.session.phones and not h.session.segmenter.tracks
    assert not h.session.presence.people and not h.session._finals
    assert h.session.trace()["ticks"] == []
    h.session.ingest(phones[0], 0, 0.0, b"\x00\x01" * 320)
    await h.session.flush()
    assert len(h.events) == count


async def test_status_shape(ids):
    phones, people = ids
    h = Harness()
    setup_table(h, dict(zip(phones, people, strict=True)))
    feed(h.session, h.clock, scenario({phones[0]: 0.0, phones[1]: -9.0, phones[2]: -12.0}, (1.0, 2.0)))
    status = h.session.status()
    for key in ("session_id", "pipeline", "uptime_s", "watermark_ms", "tuning", "reconnect_pending", "phones",
                "people", "presence", "tracks", "asr", "gpu", "latency", "curation", "counters", "calibration"):
        assert key in status
    assert status["pipeline"] == "table"
    assert {p["stream_id"] for p in status["phones"]} == set(phones)
    assert set(status["phones"][0]) >= {"stream_id", "owner_person_id", "connected", "muted", "level_db", "noise_db",
                                        "snr_db", "speech", "lag_ms", "gaps", "clipping"}
    assert len(status["presence"]["matrix_db"]) == len(people)
    assert status["calibration"]["target_s"] == h.tuning.cal_seconds_per_style


async def test_update_tuning_live_and_reconnect(ids):
    phones, people = ids
    h = Harness()
    setup_table(h, dict(zip(phones, people, strict=True)))
    live = h.session.update_tuning(h.tuning.model_copy(update={"seg_silence_ms": 400, "asr_streams": 3}))
    assert live == {"applied": ["asr_streams", "seg_silence_ms"], "reconnect": False}
    assert h.session.segmenter.tuning.seg_silence_ms == 400
    heavy = h.session.update_tuning(h.session.tuning.model_copy(update={"asr_model": "large-v3"}))
    assert heavy["reconnect"] is True and h.session.status()["reconnect_pending"] is True


async def test_lagging_phone_does_not_block(ids):
    phones, people = ids
    h = Harness()
    setup_table(h, dict(zip(phones, people, strict=True)))
    streams = scenario({phones[0]: 0.0, phones[1]: -9.0, phones[2]: -12.0}, (3.0, 5.0))
    late = streams.pop(phones[2])
    feed(h.session, h.clock, streams)
    # the third phone only sent its first second: it lags, the others keep going
    for offset in range(0, FS, FRAME):
        pcm = np.clip(late[offset:offset + FRAME] * 32768, -32768, 32767).astype("<i2").tobytes()
        h.session.ingest(phones[2], offset, offset / 16, pcm)
    h.session.pump()
    assert h.session.status()["watermark_ms"] >= 6000
    await h.session.flush()
    assert len(h.of("utterance.final")) == 1


async def test_calibration_step_sets_row_and_voiceprint(ids):
    phones, people = ids
    h = Harness()
    setup_table(h, dict(zip(phones, people, strict=True)))
    newcomer = str(uuid4())  # a person without a phone
    feed(h.session, h.clock, {sid: noise(1.0, seed=i) for i, sid in enumerate(phones)})
    started = h.session.calibration({"op": "start_step", "step_id": "s1", "person_id": newcomer, "style": "player"})
    assert started["ok"]
    streams = scenario({phones[0]: -10.0, phones[1]: 0.0, phones[2]: -4.0}, (0.5, 6.5), seconds=7.0)
    feed(h.session, h.clock, streams, start_ms=1000.0)
    assert h.session.status()["calibration"]["speech_s"] > 3
    result = h.session.calibration({"op": "end_step", "step_id": "s1"})
    assert result["ok"] and result["best_stream_id"] == phones[1]
    assert result["gains_db"][phones[1]] == 0.0 and result["gains_db"][phones[0]] < -6
    await h.session.flush()
    assert h.session.identity.has_voiceprint(newcomer)
    status = h.session.status()
    person = next(p for p in status["people"] if p["person_id"] == newcomer)
    assert "player" in person["calibrated"]
    # speech during the step is attributed to the calibrated person
    finals = h.of("utterance.final")
    assert finals and all(f["person_id"] == newcomer for f in finals)
    assert h.session.calibration({"op": "reset", "person_id": newcomer})["ok"]
    assert not h.session.identity.has_voiceprint(newcomer)


async def test_partials_skip_while_running(ids):
    phones, people = ids

    class SlowScheduler(FakeScheduler):
        async def submit(self, job):
            if job.label == "partial":
                self.jobs.append(job)
                await asyncio.sleep(3600)
            return await super().submit(job)

    scheduler = SlowScheduler()
    h = Harness(TableTuning(vad_mode="energy", asr_partials_ms=500), scheduler=scheduler)
    setup_table(h, dict(zip(phones, people, strict=True)))
    feed(h.session, h.clock, scenario({phones[0]: 0.0, phones[1]: -9.0, phones[2]: -12.0}, (1.0, 6.0), seconds=6.0))
    await asyncio.sleep(0)
    partials = [j for j in scheduler.jobs if j.label == "partial"]
    assert len(partials) == 1  # the first one never finishes: no second partial for that track
    await h.session.close(erase=True)
