"""ASR scheduler of the table pipeline (docs/TABLE_PIPELINE.md section 5).

Strict priority queue in front of a Whisper backend: N worker tasks run `backend.transcribe` in
threads, the table engine sheds low-priority jobs when the backlog grows, the model can be reloaded
live (new backend built while the old one serves) and metrics/GPU stats feed the admin console.
Never log audio or transcripts.
"""
from __future__ import annotations

import asyncio
import contextlib
import heapq
import itertools
import subprocess
import time
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np

from ..adapters.whisper_table import SAMPLE_RATE, RawASR, hallucination_reason

PRIORITY_VOICE_QUESTION, PRIORITY_FINAL, PRIORITY_ALTERNATIVE, PRIORITY_PARTIAL = 0, 1, 2, 3

HISTORY = 500
GPU_REFRESH_S = 5.0
GPU_TIMEOUT_S = 2.0
_GPU_QUERY = ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
              "--format=csv,noheader,nounits"]
_LABELS = ("final", "alt", "partial", "voice")


@dataclass
class ASRJob:
    audio: np.ndarray            # float32 mono 16 kHz
    priority: int
    session_id: str | None
    prompt: str | None = None
    beam_size: int = 1
    temperature_fallback: bool = False
    word_timestamps: bool = False
    hallucination_filter: bool = True
    no_speech_drop: float = 0.6
    logprob_drop: float = -1.0
    label: str = ""              # metrics only ("final", "alt", "partial", "voice")


@dataclass
class ASRResult(RawASR):
    filtered: str | None         # reason if the filter removed the text (text is then "")
    model_id: str
    queue_ms: float
    run_ms: float
    audio_s: float


class ASRDropped(Exception):
    """Job shed because of backlog, cancelled with its session, or superseded by a closing scheduler."""


class _Entry:
    __slots__ = ("job", "future", "enqueued", "audio_ms", "running", "cancelled")

    def __init__(self, job: ASRJob, future: asyncio.Future, enqueued: float):
        self.job, self.future, self.enqueued = job, future, enqueued
        self.audio_ms = len(job.audio) / SAMPLE_RATE * 1000.0
        self.running = False
        self.cancelled = False   # session erased while the job was running: result is discarded

    @property
    def live(self) -> bool:
        return not self.future.done()


class _Worker:
    __slots__ = ("task", "busy", "retire")

    def __init__(self) -> None:
        self.task: asyncio.Task | None = None
        self.busy = False
        self.retire = False


def _percentile(values: deque | list, pct: float) -> float:
    if not values:
        return 0.0
    data = sorted(values)
    pos = (len(data) - 1) * pct / 100.0
    low = int(pos)
    high = min(low + 1, len(data) - 1)
    return float(data[low] + (data[high] - data[low]) * (pos - low))


def _number(text: str) -> float | None:
    try:
        return float(text.strip())
    except ValueError:  # "[N/A]", "[Not Supported]"
        return None


def query_nvidia_smi() -> dict[str, Any] | None:
    """One nvidia-smi sample (first GPU) or None when the tool is missing / unusable. Blocking."""
    try:
        out = subprocess.run(_GPU_QUERY, capture_output=True, text=True, timeout=GPU_TIMEOUT_S, check=False)
    except (FileNotFoundError, PermissionError):
        raise
    except (subprocess.TimeoutExpired, OSError):
        return None
    lines = out.stdout.strip().splitlines()
    if out.returncode != 0 or not lines:
        return None
    cells = [_number(cell) for cell in lines[0].split(",")]
    if len(cells) < 5:
        return None
    util, used, total, temp, power = cells[:5]
    return {
        "util": None if util is None else int(util),
        "mem_used_mb": None if used is None else int(used),
        "mem_total_mb": None if total is None else int(total),
        "temp_c": None if temp is None else int(temp),
        "power_w": None if power is None else round(power, 1),
    }


class ASRScheduler:
    """Priorities: 0 voice question, 1 final, 2 alternative, 3 partial (strict, FIFO within a priority)."""

    def __init__(self, backend_factory: Callable[[str, str, int], Any], *, model: str, compute_type: str,
                 concurrency: int, language: str | None,
                 gpu_probe: Callable[[], dict[str, Any] | None] | None = None):
        self._factory = backend_factory
        self.model, self.compute_type = model, compute_type
        self.concurrency = max(1, int(concurrency))
        self.language = language
        self._gpu_probe = gpu_probe or query_nvidia_smi
        self._backend: Any = None
        self._heap: list[tuple[int, int, _Entry]] = []
        self._seq = itertools.count()
        self._running: set[_Entry] = set()
        self._workers: list[_Worker] = []
        self._wake = asyncio.Event()
        self._reload_lock = asyncio.Lock()
        self._reloading = False
        self._closed = False
        self._started = False
        self._last_error: str | None = None
        # metrics (bounded)
        self._run_ms: deque[float] = deque(maxlen=HISTORY)
        self._queue_ms: deque[float] = deque(maxlen=HISTORY)
        self._rtf: deque[float] = deque(maxlen=HISTORY)
        self._jobs = 0
        self._errors = 0
        self._dropped = Counter()          # partial / alternative / cancelled / closed
        self._filtered = 0
        self._by_label: Counter = Counter({label: 0 for label in _LABELS})
        # GPU sample cache
        self._gpu_cache: dict[str, Any] | None = None
        self._gpu_at = float("-inf")
        self._gpu_task: asyncio.Task | None = None
        self._gpu_missing = False

    # -- lifecycle -----------------------------------------------------------------------------------

    @property
    def model_id(self) -> str:
        return str(getattr(self._backend, "model_id", f"{self.model}/{self.compute_type}"))

    async def _build(self, model: str, compute_type: str, concurrency: int) -> Any:
        def build() -> Any:
            backend = self._factory(model, compute_type, concurrency)
            warm = getattr(backend, "warmup", None)
            if callable(warm):
                warm()
            return backend
        return await asyncio.to_thread(build)

    async def start(self) -> None:
        """Load the backend in a thread, then start the worker tasks. Raises if the load fails."""
        if self._started:
            return
        self._reloading = True
        try:
            self._backend = await self._build(self.model, self.compute_type, self.concurrency)
        except Exception as error:
            self._last_error = f"{type(error).__name__}: {str(error)[:200]}"
            raise
        finally:
            self._reloading = False
        self._started = True
        self._adjust_workers()

    async def close(self) -> None:
        self._closed = True
        workers, self._workers = self._workers, []
        for worker in workers:
            if worker.task:
                worker.task.cancel()
        for worker in workers:
            if worker.task:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await worker.task
        if self._gpu_task and not self._gpu_task.done():
            self._gpu_task.cancel()
        pending = [entry for _, _, entry in self._heap if entry.live] + [e for e in self._running if e.live]
        self._heap.clear()
        self._running.clear()
        for entry in pending:
            self._drop(entry, "closed", "scheduler closed")
        self._wake.set()

    # -- submission ----------------------------------------------------------------------------------

    async def submit(self, job: ASRJob) -> ASRResult:
        if self._closed:
            raise ASRDropped("scheduler closed")
        if not self._started:
            raise RuntimeError("ASR scheduler not started")
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        entry = _Entry(job, future, time.monotonic())
        if len(self._heap) > 256:
            self._compact()
        heapq.heappush(self._heap, (int(job.priority), next(self._seq), entry))
        self._wake.set()
        try:
            return await future
        except asyncio.CancelledError:
            # caller gave up: make sure the queued entry is ignored (a running one just finishes)
            if not future.done():
                future.cancel()
            raise

    def _compact(self) -> None:
        self._heap = [item for item in self._heap if item[2].live]
        heapq.heapify(self._heap)

    def _queued(self) -> list[tuple[int, int, _Entry]]:
        return [item for item in self._heap if item[2].live]

    def _drop(self, entry: _Entry, kind: str, reason: str) -> None:
        self._dropped[kind] += 1
        if entry.live:
            entry.future.set_exception(ASRDropped(reason))

    # -- backlog / shedding / cancel -----------------------------------------------------------------

    def backlog_ms(self, session_id: str | None = None) -> float:
        """Audio duration queued + running (optionally for one session)."""
        total = 0.0
        for _, _, entry in self._heap:
            if entry.live and (session_id is None or entry.job.session_id == session_id):
                total += entry.audio_ms
        for entry in self._running:
            if session_id is None or entry.job.session_id == session_id:
                total += entry.audio_ms
        return total

    def shed(self, *, max_backlog_ms: float) -> int:
        """Drop queued partials (oldest first) then alternatives until the backlog fits. Returns the drops."""
        backlog = self.backlog_ms()
        if backlog <= max_backlog_ms:
            return 0
        dropped = 0
        for priority, kind in ((PRIORITY_PARTIAL, "partial"), (PRIORITY_ALTERNATIVE, "alternative")):
            victims = sorted((item for item in self._queued() if item[0] == priority), key=lambda item: item[1])
            for _, _, entry in victims:
                if backlog <= max_backlog_ms:
                    return dropped
                backlog -= entry.audio_ms
                self._drop(entry, kind, f"shed {kind}")
                dropped += 1
        return dropped

    def cancel_session(self, session_id: str | None) -> None:
        """Erase: drop the session's queued jobs and discard the results of its running ones."""
        if session_id is None:
            return
        for _, _, entry in self._queued():
            if entry.job.session_id == session_id:
                self._drop(entry, "cancelled", "session cancelled")
        for entry in self._running:
            if entry.job.session_id == session_id:
                entry.cancelled = True

    # -- workers -------------------------------------------------------------------------------------

    def _adjust_workers(self) -> None:
        if self._closed:
            return
        active = [w for w in self._workers if not w.retire]
        while len(active) < self.concurrency:
            worker = _Worker()
            worker.task = asyncio.get_running_loop().create_task(self._worker_loop(worker))
            self._workers.append(worker)
            active.append(worker)
        # surplus: idle workers are cancelled, busy ones retire after their current job
        surplus = sorted(active, key=lambda w: w.busy)[: max(0, len(active) - self.concurrency)]
        for worker in surplus:
            worker.retire = True
            if not worker.busy and worker.task:
                worker.task.cancel()
        self._workers = [w for w in self._workers if not (w.retire and not w.busy)]

    def _pop_live(self) -> _Entry | None:
        while self._heap:
            _, _, entry = heapq.heappop(self._heap)
            if entry.live:
                return entry
        return None

    async def _worker_loop(self, worker: _Worker) -> None:
        try:
            while not self._closed and not worker.retire:
                entry = self._pop_live()
                if entry is None:
                    self._wake.clear()
                    await self._wake.wait()
                    continue
                worker.busy = True
                try:
                    await self._run(entry)
                finally:
                    worker.busy = False
        finally:
            if worker in self._workers and worker.retire:
                self._workers.remove(worker)

    async def _run(self, entry: _Entry) -> None:
        job, backend = entry.job, self._backend
        started = time.monotonic()
        queue_ms = (started - entry.enqueued) * 1000.0
        entry.running = True
        self._running.add(entry)
        try:
            raw: RawASR = await asyncio.to_thread(
                backend.transcribe, job.audio, prompt=job.prompt, beam_size=job.beam_size,
                temperature_fallback=job.temperature_fallback, word_timestamps=job.word_timestamps)
        except asyncio.CancelledError:
            if entry.live:
                self._drop(entry, "closed", "scheduler closed")
            raise
        except Exception as error:  # backend failure: report to the submitter, keep serving
            self._errors += 1
            self._last_error = f"{type(error).__name__}: {str(error)[:200]}"
            if entry.live:
                entry.future.set_exception(error)
            return
        finally:
            entry.running = False
            self._running.discard(entry)
        run_ms = (time.monotonic() - started) * 1000.0
        if not entry.live:
            return
        if entry.cancelled:
            self._drop(entry, "cancelled", "session cancelled")
            return
        audio_s = len(job.audio) / SAMPLE_RATE
        result = self._finish(job, raw, getattr(backend, "model_id", self.model_id), queue_ms, run_ms, audio_s)
        self._jobs += 1
        self._by_label[job.label or "other"] += 1
        self._run_ms.append(run_ms)
        self._queue_ms.append(queue_ms)
        if audio_s > 0:
            self._rtf.append(run_ms / 1000.0 / audio_s)
        if result.filtered:
            self._filtered += 1
        entry.future.set_result(result)

    @staticmethod
    def _finish(job: ASRJob, raw: RawASR, model_id: str, queue_ms: float, run_ms: float,
                audio_s: float) -> ASRResult:
        reason = None
        if job.hallucination_filter and raw.text.strip():
            reason = hallucination_reason(raw.text, raw.avg_logprob, raw.no_speech_prob, audio_s,
                                          no_speech_drop=job.no_speech_drop, logprob_drop=job.logprob_drop)
        if reason:
            return ASRResult("", [], [] if raw.words is not None else None, raw.avg_logprob, raw.no_speech_prob,
                             raw.language, reason, model_id, queue_ms, run_ms, audio_s)
        return ASRResult(raw.text, raw.segments, raw.words, raw.avg_logprob, raw.no_speech_prob, raw.language,
                         None, model_id, queue_ms, run_ms, audio_s)

    # -- live reconfiguration ------------------------------------------------------------------------

    async def reconfigure(self, *, model: str, compute_type: str, concurrency: int) -> bool:
        """Build the new backend in a thread while the old one serves, then swap; queued jobs are kept.

        Returns True when applied (or nothing to do); False when the load failed (old backend kept,
        `last_error` recorded). Concurrency is also the Whisper num_workers, hence a reload.
        """
        concurrency = max(1, int(concurrency))
        async with self._reload_lock:
            if self._closed:
                return False
            if (model, compute_type, concurrency) == (self.model, self.compute_type, self.concurrency):
                return True
            self._reloading = True
            try:
                backend = await self._build(model, compute_type, concurrency)
            except Exception as error:
                self._last_error = f"{type(error).__name__}: {str(error)[:200]}"
                return False
            finally:
                self._reloading = False
            if self._closed:
                return False
            self._backend = backend  # jobs already running finish on the old backend
            self.model, self.compute_type, self.concurrency = model, compute_type, concurrency
            self._last_error = None
            self._started = True
            self._adjust_workers()
            return True

    # -- metrics / GPU -------------------------------------------------------------------------------

    def metrics(self) -> dict[str, Any]:
        queued = self._queued()
        by_priority = Counter(str(item[0]) for item in queued)
        return {
            "model": self.model, "compute_type": self.compute_type, "model_id": self.model_id,
            "concurrency": self.concurrency, "reloading": self._reloading,
            "queued": len(queued), "running": len(self._running), "backlog_ms": round(self.backlog_ms()),
            "queued_by_priority": dict(by_priority),
            "run_ms_p50": round(_percentile(self._run_ms, 50)),
            "queue_ms_p50": round(_percentile(self._queue_ms, 50)),
            "queue_ms_p95": round(_percentile(self._queue_ms, 95)),
            "rtf_p50": round(_percentile(self._rtf, 50), 3),
            "jobs": self._jobs, "errors": self._errors,
            "dropped_partials": self._dropped["partial"],
            "dropped_alternatives": self._dropped["alternative"],
            "dropped_cancelled": self._dropped["cancelled"],
            "filtered": self._filtered,
            "by_label": dict(self._by_label),
            "last_error": self._last_error,
        }

    def gpu(self) -> dict[str, Any] | None:
        """Last nvidia-smi sample; refreshed in a thread at most every 5 s, never blocks."""
        if self._gpu_missing or self._closed:
            return None
        if time.monotonic() - self._gpu_at >= GPU_REFRESH_S and (self._gpu_task is None or self._gpu_task.done()):
            try:
                self._gpu_task = asyncio.get_running_loop().create_task(self._refresh_gpu())
            except RuntimeError:
                pass  # no running loop (sync caller): serve the cache
        return dict(self._gpu_cache) if self._gpu_cache else None

    async def _refresh_gpu(self) -> None:
        try:
            sample = await asyncio.to_thread(self._gpu_probe)
        except (FileNotFoundError, PermissionError):
            self._gpu_missing = True
            self._gpu_cache = None
            return
        except Exception:
            sample = None
        self._gpu_at = time.monotonic()
        if sample is not None:
            self._gpu_cache = sample
