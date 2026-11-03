"""ASR scheduler + table Whisper helpers (docs/TABLE_PIPELINE.md section 5). No model, no GPU."""
import asyncio
import threading

import numpy as np
import pytest
from dungeonbot_worker.adapters.whisper_table import (
    DISFLUENCY_PROMPT,
    PROMPT_MAX_CHARS,
    MockTableASR,
    RawASR,
    build_prompt,
    hallucination_reason,
)
from dungeonbot_worker.table.scheduler import (
    PRIORITY_ALTERNATIVE,
    PRIORITY_FINAL,
    PRIORITY_PARTIAL,
    PRIORITY_VOICE_QUESTION,
    ASRDropped,
    ASRJob,
    ASRResult,
    ASRScheduler,
)

SR = 16000


def audio(tag: int, seconds: float = 1.0) -> np.ndarray:
    """Float32 audio whose first sample identifies the job to the fake backend."""
    data = np.zeros(int(SR * seconds), dtype=np.float32)
    data[0] = float(tag)
    return data


class FakeBackend:
    """Blocks every call until `gate` is set (when gated); records the start order by job tag."""

    def __init__(self, name: str = "fake", gated: bool = True, text: str = "bonjour tout le monde"):
        self.model_id = f"fake:{name}"
        self.gate = threading.Event()
        if not gated:
            self.gate.set()
        self.order: list[int] = []
        self.text = text
        self.lock = threading.Lock()

    def transcribe(self, audio, *, prompt, beam_size, temperature_fallback, word_timestamps):
        with self.lock:
            self.order.append(int(audio[0]))
        assert self.gate.wait(10), "test gate never released"
        return RawASR(self.text, [(0.0, len(audio) / SR, self.text, -0.2, 0.01)], None, -0.2, 0.01, "fr")


@pytest.fixture
async def make_scheduler():
    created: list[tuple[ASRScheduler, list[FakeBackend]]] = []

    async def make(*, concurrency: int = 1, gated: bool = True, text: str = "bonjour tout le monde",
                   fail_models: tuple[str, ...] = ()):
        backends: list[FakeBackend] = []

        def factory(model: str, compute_type: str, workers: int):
            if model in fail_models:
                raise RuntimeError("model load failed")
            backend = FakeBackend(f"{model}/{compute_type}/{workers}", gated=gated, text=text)
            backends.append(backend)
            return backend

        scheduler = ASRScheduler(factory, model="m1", compute_type="float16", concurrency=concurrency,
                                 language="fr", gpu_probe=None)
        await scheduler.start()
        created.append((scheduler, backends))
        return scheduler, backends

    yield make
    for scheduler, backends in created:
        for backend in backends:
            backend.gate.set()
        await scheduler.close()


def job(tag: int, priority: int, session_id: str | None = "s1", seconds: float = 1.0, label: str = "final",
        **kw) -> ASRJob:
    return ASRJob(audio=audio(tag, seconds), priority=priority, session_id=session_id, label=label, **kw)


async def enqueue(scheduler: ASRScheduler, j: ASRJob) -> asyncio.Task:
    task = asyncio.create_task(scheduler.submit(j))
    await asyncio.sleep(0)  # submit() pushes before its first await
    return task


async def wait_running(scheduler: ASRScheduler, count: int = 1, timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while scheduler.metrics()["running"] < count:
            await asyncio.sleep(0.01)


# ------------------------------------------------------------------------------------ scheduler


async def test_strict_priority_then_fifo(make_scheduler):
    scheduler, backends = await make_scheduler(concurrency=1)
    blocker = await enqueue(scheduler, job(99, PRIORITY_PARTIAL))
    await wait_running(scheduler)
    tasks = {
        1: await enqueue(scheduler, job(1, PRIORITY_PARTIAL)),
        2: await enqueue(scheduler, job(2, PRIORITY_ALTERNATIVE)),
        3: await enqueue(scheduler, job(3, PRIORITY_FINAL)),
        4: await enqueue(scheduler, job(4, PRIORITY_VOICE_QUESTION)),
        5: await enqueue(scheduler, job(5, PRIORITY_FINAL)),
        6: await enqueue(scheduler, job(6, PRIORITY_PARTIAL)),
    }
    backends[0].gate.set()
    results = await asyncio.gather(blocker, *tasks.values())
    assert backends[0].order == [99, 4, 3, 5, 2, 1, 6]
    assert all(isinstance(r, ASRResult) and r.text and r.filtered is None for r in results)
    assert results[0].audio_s == pytest.approx(1.0)
    assert results[0].model_id == backends[0].model_id


async def test_concurrency_runs_jobs_in_parallel(make_scheduler):
    scheduler, backends = await make_scheduler(concurrency=2)
    tasks = [await enqueue(scheduler, job(i, PRIORITY_FINAL)) for i in range(3)]
    await wait_running(scheduler, 2)
    await asyncio.sleep(0.05)
    assert scheduler.metrics()["running"] == 2
    assert scheduler.metrics()["queued"] == 1
    backends[0].gate.set()
    await asyncio.gather(*tasks)
    assert scheduler.metrics()["jobs"] == 3


async def test_backlog_ms_counts_queued_and_running_per_session(make_scheduler):
    scheduler, backends = await make_scheduler(concurrency=1)
    running = await enqueue(scheduler, job(1, PRIORITY_FINAL, "a", seconds=2.0))
    await wait_running(scheduler)
    queued_a = await enqueue(scheduler, job(2, PRIORITY_FINAL, "a", seconds=1.0))
    queued_b = await enqueue(scheduler, job(3, PRIORITY_FINAL, "b", seconds=0.5))
    assert scheduler.backlog_ms() == pytest.approx(3500)
    assert scheduler.backlog_ms("a") == pytest.approx(3000)
    assert scheduler.backlog_ms("b") == pytest.approx(500)
    assert scheduler.backlog_ms("zzz") == 0
    backends[0].gate.set()
    await asyncio.gather(running, queued_a, queued_b)
    assert scheduler.backlog_ms() == 0


async def test_shed_drops_partials_then_alternatives_never_finals(make_scheduler):
    scheduler, backends = await make_scheduler(concurrency=1)
    blocker = await enqueue(scheduler, job(99, PRIORITY_FINAL))
    await wait_running(scheduler)
    partials = [await enqueue(scheduler, job(10 + i, PRIORITY_PARTIAL, label="partial")) for i in range(3)]
    alts = [await enqueue(scheduler, job(20 + i, PRIORITY_ALTERNATIVE, label="alt")) for i in range(2)]
    final = await enqueue(scheduler, job(30, PRIORITY_FINAL))
    voice = await enqueue(scheduler, job(31, PRIORITY_VOICE_QUESTION, label="voice"))
    assert scheduler.backlog_ms() == pytest.approx(8000)

    assert scheduler.shed(max_backlog_ms=10000) == 0
    # 8000 -> 6000: the two OLDEST partials go first
    assert scheduler.shed(max_backlog_ms=6500) == 2
    for task in partials[:2]:
        with pytest.raises(ASRDropped):
            await task
    assert not partials[2].done()
    # everything sheddable: last partial then both alternatives; final/voice/running stay
    assert scheduler.shed(max_backlog_ms=0) == 3
    for task in [partials[2], *alts]:
        with pytest.raises(ASRDropped):
            await task
    assert scheduler.backlog_ms() == pytest.approx(3000)  # blocker (running) + final + voice
    assert scheduler.shed(max_backlog_ms=0) == 0
    backends[0].gate.set()
    await asyncio.gather(blocker, final, voice)
    metrics = scheduler.metrics()
    assert metrics["dropped_partials"] == 3
    assert metrics["dropped_alternatives"] == 2
    assert metrics["by_label"]["voice"] == 1


async def test_shed_partial_before_alternative_even_if_alternative_is_older(make_scheduler):
    scheduler, backends = await make_scheduler(concurrency=1)
    blocker = await enqueue(scheduler, job(99, PRIORITY_FINAL))
    await wait_running(scheduler)
    alt = await enqueue(scheduler, job(1, PRIORITY_ALTERNATIVE, label="alt"))
    partial = await enqueue(scheduler, job(2, PRIORITY_PARTIAL, label="partial"))
    assert scheduler.shed(max_backlog_ms=2000) == 1
    with pytest.raises(ASRDropped):
        await partial
    assert not alt.done()
    backends[0].gate.set()
    await asyncio.gather(blocker, alt)


async def test_cancel_session_drops_queued_and_discards_running(make_scheduler):
    scheduler, backends = await make_scheduler(concurrency=1)
    running = await enqueue(scheduler, job(1, PRIORITY_FINAL, "erased"))
    await wait_running(scheduler)
    queued_erased = [await enqueue(scheduler, job(2 + i, PRIORITY_FINAL, "erased")) for i in range(2)]
    queued_kept = await enqueue(scheduler, job(10, PRIORITY_FINAL, "kept"))
    scheduler.cancel_session("erased")
    for task in queued_erased:
        with pytest.raises(ASRDropped):
            await task
    backends[0].gate.set()
    with pytest.raises(ASRDropped):  # was running when the session was erased: result discarded
        await running
    assert (await queued_kept).text
    assert scheduler.metrics()["dropped_cancelled"] == 3
    assert backends[0].order == [1, 10]
    scheduler.cancel_session("unknown")  # no-op


async def test_caller_cancel_skips_queued_job(make_scheduler):
    scheduler, backends = await make_scheduler(concurrency=1)
    blocker = await enqueue(scheduler, job(1, PRIORITY_FINAL))
    await wait_running(scheduler)
    abandoned = await enqueue(scheduler, job(2, PRIORITY_FINAL))
    kept = await enqueue(scheduler, job(3, PRIORITY_FINAL))
    abandoned.cancel()
    await asyncio.sleep(0)
    assert scheduler.metrics()["queued"] == 1
    backends[0].gate.set()
    await asyncio.gather(blocker, kept)
    assert backends[0].order == [1, 3]


async def test_reconfigure_swaps_backend_without_losing_queued_jobs(make_scheduler):
    scheduler, backends = await make_scheduler(concurrency=1)
    old = backends[0]
    blocker = await enqueue(scheduler, job(1, PRIORITY_FINAL))
    await wait_running(scheduler)
    queued = [await enqueue(scheduler, job(2 + i, PRIORITY_FINAL)) for i in range(2)]
    # the next backend is built ungated (factory gated=True is overridden below)
    original_factory = scheduler._factory

    def factory(model, compute_type, workers):
        backend = original_factory(model, compute_type, workers)
        backend.gate.set()
        return backend

    scheduler._factory = factory
    assert await scheduler.reconfigure(model="m2", compute_type="int8_float16", concurrency=2) is True
    assert len(backends) == 2
    new = backends[1]
    assert (scheduler.model, scheduler.compute_type, scheduler.concurrency) == ("m2", "int8_float16", 2)
    metrics = scheduler.metrics()
    assert metrics["reloading"] is False and metrics["model"] == "m2" and metrics["concurrency"] == 2
    results = await asyncio.gather(*queued)  # served by the new backend while the old job still runs
    assert {r.model_id for r in results} == {new.model_id}
    assert not blocker.done()
    old.gate.set()
    assert (await blocker).model_id == old.model_id
    assert sorted(new.order) == [2, 3]
    # same values again: nothing to reload
    assert await scheduler.reconfigure(model="m2", compute_type="int8_float16", concurrency=2) is True
    assert len(backends) == 2


async def test_reconfigure_reports_reloading_and_shrinks_workers(make_scheduler):
    scheduler, backends = await make_scheduler(concurrency=2)
    build_started, release_build = threading.Event(), threading.Event()
    original_factory = scheduler._factory

    def slow_factory(model, compute_type, workers):
        build_started.set()
        assert release_build.wait(10)
        backend = original_factory(model, compute_type, workers)
        backend.gate.set()
        return backend

    scheduler._factory = slow_factory
    task = asyncio.create_task(scheduler.reconfigure(model="m1", compute_type="float16", concurrency=1))
    async with asyncio.timeout(3):
        while not build_started.is_set():
            await asyncio.sleep(0.01)
    assert scheduler.metrics()["reloading"] is True
    # the old backend keeps serving during the reload
    backends[0].gate.set()
    assert (await scheduler.submit(job(1, PRIORITY_FINAL))).model_id == backends[0].model_id
    release_build.set()
    assert await task is True
    assert scheduler.metrics()["reloading"] is False
    await asyncio.sleep(0.05)
    assert sum(1 for w in scheduler._workers if not w.retire) == 1
    assert (await scheduler.submit(job(2, PRIORITY_FINAL))).model_id == backends[1].model_id


async def test_reconfigure_failure_keeps_old_backend(make_scheduler):
    scheduler, backends = await make_scheduler(concurrency=1, gated=False, fail_models=("broken",))
    assert await scheduler.reconfigure(model="broken", compute_type="float16", concurrency=1) is False
    metrics = scheduler.metrics()
    assert metrics["model"] == "m1" and metrics["reloading"] is False
    assert "model load failed" in metrics["last_error"]
    result = await scheduler.submit(job(1, PRIORITY_FINAL))
    assert result.model_id == backends[0].model_id


async def test_hallucination_filter_in_scheduler(make_scheduler):
    scheduler, _ = await make_scheduler(concurrency=1, gated=False, text="Sous-titrage ST' 501")
    filtered = await scheduler.submit(job(1, PRIORITY_FINAL))
    assert filtered.text == "" and filtered.filtered and filtered.segments == []
    kept = await scheduler.submit(job(2, PRIORITY_FINAL, hallucination_filter=False))
    assert kept.text == "Sous-titrage ST' 501" and kept.filtered is None
    assert scheduler.metrics()["filtered"] == 1


async def test_backend_error_propagates_and_scheduler_survives(make_scheduler):
    scheduler, backends = await make_scheduler(concurrency=1, gated=False)
    real = backends[0].transcribe
    calls = {"n": 0}

    def flaky(audio, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("boom")
        return real(audio, **kw)

    backends[0].transcribe = flaky
    with pytest.raises(ValueError):
        await scheduler.submit(job(1, PRIORITY_FINAL))
    assert (await scheduler.submit(job(2, PRIORITY_FINAL))).text
    metrics = scheduler.metrics()
    assert metrics["errors"] == 1 and "ValueError" in metrics["last_error"] and metrics["jobs"] == 1


async def test_metrics_shape_and_values(make_scheduler):
    scheduler, _ = await make_scheduler(concurrency=2, gated=False)
    await asyncio.gather(*[scheduler.submit(job(i, PRIORITY_FINAL, label=label))
                           for i, label in enumerate(["final", "final", "alt", "partial"])])
    metrics = scheduler.metrics()
    for key in ("model", "compute_type", "concurrency", "reloading", "queued", "running", "backlog_ms",
                "run_ms_p50", "queue_ms_p50", "queue_ms_p95", "rtf_p50", "jobs", "dropped_partials",
                "dropped_alternatives", "filtered", "by_label", "last_error"):
        assert key in metrics
    assert metrics["jobs"] == 4 and metrics["queued"] == 0 and metrics["running"] == 0
    assert metrics["by_label"] == {"final": 2, "alt": 1, "partial": 1, "voice": 0}
    assert metrics["rtf_p50"] >= 0 and metrics["last_error"] is None


async def test_close_fails_pending_jobs_and_refuses_new_ones(make_scheduler):
    scheduler, backends = await make_scheduler(concurrency=1)
    running = await enqueue(scheduler, job(1, PRIORITY_FINAL))
    await wait_running(scheduler)
    queued = await enqueue(scheduler, job(2, PRIORITY_FINAL))
    await scheduler.close()
    backends[0].gate.set()
    for task in (running, queued):
        with pytest.raises(ASRDropped):
            await task
    with pytest.raises(ASRDropped):
        await scheduler.submit(job(3, PRIORITY_FINAL))


async def test_gpu_sample_is_cached_and_never_blocks():
    calls = {"n": 0}

    def probe():
        calls["n"] += 1
        return {"util": 35, "mem_used_mb": 9000, "mem_total_mb": 24576, "temp_c": 61, "power_w": 180.0}

    scheduler = ASRScheduler(lambda m, c, w: MockTableASR(), model="m", compute_type="c", concurrency=1,
                             language="fr", gpu_probe=probe)
    await scheduler.start()
    try:
        assert scheduler.gpu() is None  # first call: refresh scheduled, nothing cached yet
        await asyncio.sleep(0.1)
        sample = scheduler.gpu()
        assert sample == {"util": 35, "mem_used_mb": 9000, "mem_total_mb": 24576, "temp_c": 61, "power_w": 180.0}
        scheduler.gpu()
        scheduler.gpu()
        await asyncio.sleep(0.05)
        assert calls["n"] == 1  # within 5 s: served from the cache
    finally:
        await scheduler.close()


async def test_gpu_none_when_nvidia_smi_missing():
    def probe():
        raise FileNotFoundError("nvidia-smi")

    scheduler = ASRScheduler(lambda m, c, w: MockTableASR(), model="m", compute_type="c", concurrency=1,
                             language="fr", gpu_probe=probe)
    await scheduler.start()
    try:
        assert scheduler.gpu() is None
        await asyncio.sleep(0.1)
        assert scheduler.gpu() is None
    finally:
        await scheduler.close()


async def test_scheduler_with_mock_backend_end_to_end():
    scheduler = ASRScheduler(lambda m, c, w: MockTableASR(m, c, w, "fr"), model="mock", compute_type="none",
                             concurrency=2, language="fr")
    await scheduler.start()
    try:
        result = await scheduler.submit(job(1, PRIORITY_VOICE_QUESTION, seconds=2.0, word_timestamps=True,
                                            label="voice"))
        assert result.text == "mock 2.0s" and result.model_id == "mock:mock/none"
        assert result.words and result.words[0][2] == "mock"
        assert result.audio_s == pytest.approx(2.0) and result.queue_ms >= 0 and result.run_ms >= 0
    finally:
        await scheduler.close()


# ------------------------------------------------------------------------------------ MockTableASR


def test_mock_table_asr_shape():
    backend = MockTableASR(num_workers=2)
    assert backend.model_id == "mock:mock/mock"
    raw = backend.transcribe(audio(0, 1.5), prompt="p", beam_size=1, temperature_fallback=False,
                             word_timestamps=False)
    assert isinstance(raw, RawASR)
    assert raw.text == "mock 1.5s" and raw.words is None and raw.language == "fr"
    assert raw.segments == [(0.0, pytest.approx(1.5), "mock 1.5s", raw.avg_logprob, raw.no_speech_prob)]
    assert raw.avg_logprob == -0.25 and raw.no_speech_prob == 0.02
    assert backend.last_prompt == "p" and backend.calls == 1
    again = backend.transcribe(audio(0, 1.5), prompt=None, beam_size=1, temperature_fallback=False,
                               word_timestamps=False)
    assert again == raw  # deterministic


def test_mock_table_asr_words_text_and_empty():
    backend = MockTableASR(text="un deux trois quatre")
    raw = backend.transcribe(audio(0, 2.0), prompt=None, beam_size=1, temperature_fallback=False,
                             word_timestamps=True)
    assert [w[2] for w in raw.words] == ["un", "deux", "trois", "quatre"]
    assert raw.words[0][0] == 0.0 and raw.words[-1][1] == pytest.approx(2.0)
    silent = MockTableASR(text="")
    out = silent.transcribe(audio(0), prompt=None, beam_size=1, temperature_fallback=False, word_timestamps=True)
    assert out.text == "" and out.segments == [] and out.avg_logprob is None


# ------------------------------------------------------------------------------------ build_prompt


def test_build_prompt_off_and_empty():
    assert build_prompt("off", names=["Robin"], characters=[], dictionary=[], speaker_context="x") is None
    assert build_prompt("campaign", names=[], characters=[], dictionary=[], speaker_context=None) is None
    assert build_prompt("bogus", names=["Robin"], characters=[], dictionary=[], speaker_context=None) is None


def test_build_prompt_campaign_dedupes_and_lists():
    prompt = build_prompt("campaign", names=["Robin", "robin", " Alice "], characters=["Thorin", "Alice"],
                          dictionary=["Waterdeep", "thorin", "Neverwinter", "waterdeep"], speaker_context=None)
    assert prompt.count("Robin") == 1 and prompt.count("Thorin") == 1 and prompt.count("Waterdeep") == 1
    assert "Alice" in prompt and "Neverwinter" in prompt
    assert prompt.endswith(".")


def test_build_prompt_disfluency_and_both():
    assert build_prompt("disfluency", names=["Robin"], characters=[], dictionary=[], speaker_context=None) \
        == DISFLUENCY_PROMPT
    both = build_prompt("both", names=["Robin"], characters=["Thorin"], dictionary=[], speaker_context=None)
    assert both.startswith(DISFLUENCY_PROMPT) and "Robin" in both and "Thorin" in both


def test_build_prompt_caps_length_on_word_boundaries():
    names = [f"Joueur{i}" for i in range(40)]
    characters = [f"Personnage{i}" for i in range(40)]
    lexicon = [f"mot{i}anormalementlong" for i in range(400)]
    context = "blah " * 200
    for mode in ("campaign", "both"):
        prompt = build_prompt(mode, names=names, characters=characters, dictionary=lexicon,
                              speaker_context=context)
        assert len(prompt) <= PROMPT_MAX_CHARS
        assert "Joueur0" in prompt  # names are kept first
        for token in prompt.replace(".", " ").replace(",", " ").replace(":", " ").split():
            # whole words only: no item is cut in the middle
            assert not token.startswith("mot") or token.endswith("anormalementlong")
            assert not token.startswith("Personnage") or token == "Personnages" or token[len("Personnage"):].isdigit()


def test_build_prompt_speaker_context_is_appended_and_truncated():
    context = "On avance vers la porte " + "du donjon " * 60 + "et voilà la fin"
    prompt = build_prompt("campaign", names=["Robin"], characters=[], dictionary=[], speaker_context=context)
    assert prompt.endswith("et voilà la fin")  # the END of the last line is what helps the next one
    assert len(prompt) <= PROMPT_MAX_CHARS
    short = build_prompt("off", names=[], characters=[], dictionary=[], speaker_context="salut")
    assert short is None
    only_context = build_prompt("disfluency", names=[], characters=[], dictionary=[], speaker_context="Salut tout le monde")
    assert only_context.endswith("Salut tout le monde")


# ------------------------------------------------------------------------------------ hallucination


def reason(text, lp=-0.3, nsp=0.05, audio_s=3.0, **kw):
    return hallucination_reason(text, lp, nsp, audio_s, no_speech_drop=kw.pop("nsd", 0.6),
                                logprob_drop=kw.pop("lpd", -1.0), **kw)


@pytest.mark.parametrize("text", [
    "Sous-titrage ST' 501",
    "Sous-titres réalisés par la communauté d'Amara.org",
    "Merci d'avoir regardé cette vidéo !",
    "Abonnez-vous",
    "Sous-titrage Société Radio-Canada",
    "...",
    "…",
    "Thank you for watching",
    "♪ ♪",
    "Merci.",
    "   ",
    "",
])
def test_hallucination_known_phrases(text):
    assert reason(text) is not None


@pytest.mark.parametrize("text", [
    "On entre dans la taverne et on demande une chambre",
    "Je lance un dé de perception",
    "Merci Robin, mais je préfère rester ici ce soir",
    "Euh, ben, du coup je sais pas, hein",
    "Non non, je ne crois pas",
])
def test_hallucination_keeps_real_speech(text):
    assert reason(text) is None


def test_hallucination_repetition():
    assert reason("ha ha ha ha ha ha") == "repetition"
    assert reason("c'est bon c'est bon c'est bon c'est bon") == "repetition"
    assert reason("oui oui oui") is None  # only 3 repeats
    assert reason("et alors on y va et alors on y va") is None


def test_hallucination_compression_ratio_and_loop_text():
    assert reason("bonjour à tous", compression_ratio=3.1) == "compression"
    assert reason("bonjour à tous", compression_ratio=1.2) is None
    looped = " ".join(["la porte est ouverte devant nous maintenant"] * 12)
    assert reason(looped, audio_s=60.0) in ("repetition", "compression")


def test_hallucination_no_speech_and_logprob_gate():
    assert reason("qui sait peut-être", lp=-1.5, nsp=0.8) == "no_speech"
    assert reason("qui sait peut-être", lp=-0.5, nsp=0.8) is None      # confident: kept
    assert reason("qui sait peut-être", lp=-1.5, nsp=0.2) is None      # speech likely: kept
    assert reason("qui sait peut-être", lp=-1.5, nsp=0.8, nsd=0.9) is None
    assert reason("qui sait peut-être", lp=None, nsp=None) is None


def test_hallucination_words_per_second():
    text = "un deux trois quatre cinq six sept huit neuf dix"
    assert reason(text, audio_s=1.0) == "too_fast"
    assert reason(text, audio_s=4.0) is None
