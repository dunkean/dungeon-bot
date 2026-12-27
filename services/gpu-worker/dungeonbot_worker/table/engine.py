"""TableSession: multi-phone table pipeline of one lobby (docs/TABLE_PIPELINE.md sections 7-9).

ingest() (sync, cheap) writes each phone's PCM into its ring on the common timeline and computes the
frame metrics (level, noise floor, VAD, clipping). A tick task (every 100 ms) processes the slots up to
the watermark (latest slot reached by every phone not lagging more than max_phone_lag_ms): presence
estimation -> segmenter (when nobody streams any more, the open tracks are closed after
seg_silence_ms of wall clock) -> on each closed track an asyncio task runs the ASR jobs of the best phone
(+ alternatives) through the shared ASRScheduler, the identity fusion, emits utterance.final and the
speaker event, learns the presence row and hands a CurationItem to the batcher. Partials run on the
most recent open track. Never logs audio, text or embeddings; all buffers are bounded and erase purges
them.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from collections import Counter, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np
from dungeonbot_contracts import Category
from dungeonbot_contracts.table_tuning import TableTuning, changed_keys, needs_reconnect

from ..adapters.whisper_table import build_prompt
from .identity import IdentityDecision, IdentityResolver
from .levels import FRAME, SAMPLE_RATE, SLOT_MS, FrameVAD, NoiseFloor, frame_levels
from .presence import ANON, PresenceModel
from .ring import PhoneRing
from .scheduler import PRIORITY_ALTERNATIVE, PRIORITY_FINAL, PRIORITY_PARTIAL, ASRDropped, ASRJob
from .segmenter import ClosedTrack, Segmenter, Track, ms_to_slots
from .trust import SpeakerTrust
from .types import Alternative, CurationItem, CurationResult, SpeakerCandidate

if TYPE_CHECKING:
    from ..config import WorkerSettings

TICK_S = 0.1
MAX_SLOTS_PER_PUMP = 25           # 0.5 s of timeline per pump (<~0.1 s of CPU); the loop yields between pumps
TRACE_TICKS = 3000
LATENCY_HISTORY = 500
FINALS_KEPT = 400                 # utterance.final values kept for the classification event
CAL_MAX_FRAMES = 3000             # 60 s of calibration speech frames
CAL_MIN_SPEECH_S = 3.0
CAL_RESULTS_KEPT = 64
DISCONNECTED_PURGE_S = 600.0      # phones gone that long lose their column (and their audio)
ACTIVITY_ALPHA = 0.04             # per-frame EMA of "speaking" (~0.5 s)
NOISE_SYNC_S = 1.0
MAX_TEXT = 12000
MAX_SOURCES = 24
EXTRA_RING_S = 10.0               # ring >= seg_max_s + this, so a closing track is always in RAM
TRUST_PROFILE_CLEAR = 0.6         # level profile "clear" enough to count as one of the two trust sources
PROFILE_WEIGHT = 0.75             # utterance-level level-profile posterior vs mean of frame posteriors


@dataclass
class TableDeps:
    config: WorkerSettings
    embedding: Any                                           # .extract(float32) -> vector, .model_id
    vad_factory: Callable[[], Any]                          # Silero per phone (.probability(audio))
    scheduler: Any                                           # ASRScheduler
    emit: Callable[[str, str | None, dict], Awaitable[None]]
    next_revision_peek: Callable[[str], int]
    curation_factory: Callable[[TableSession], Any] | None = None
    classify_fallback: Callable[[CurationItem], Awaitable[CurationResult | None]] | None = None
    clock: Callable[[], float] | None = None                # tests: fake monotonic clock
    archive_factory: Callable[[TableSession], Any] | None = None  # durable archive (table/archive.py)


class PhoneState:
    def __init__(self, stream_id: str, owner: str | None, tuning: TableTuning, vad_factory: Callable[[], Any] | None,
                 now: float):
        self.stream_id, self.owner = stream_id, owner
        self.ring = PhoneRing(max(tuning.ring_seconds, tuning.seg_max_s + EXTRA_RING_S))
        self.noise = NoiseFloor(tuning.noise_window_s)
        self.vad = FrameVAD(tuning.vad_mode, vad_factory)
        self.connected, self.muted = True, False
        self.gaps = 0
        self.last_seen = now
        self.disconnected_at: float | None = None
        self.level_db, self.snr_db, self.vad_prob, self.clipping = -100.0, 0.0, 0.0, 0.0

    def threshold(self, tuning: TableTuning) -> float:
        return tuning.vad_threshold if self.vad.mode == "silero" else 0.5


def _percentile(values: deque, pct: float) -> float:
    return round(float(np.percentile(list(values), pct)), 1) if values else 0.0


def _finite(value: Any) -> float | None:
    return float(value) if value is not None and np.isfinite(value) else None


def _dedupe_words(words: list[tuple[float, float, str, float]] | None, shared_s: float) -> str | None:
    """Text of the words whose middle is after the shared region (None when no word timestamps)."""
    if not words:
        return None
    kept = [w for w in words if (w[0] + w[1]) / 2 >= shared_s]
    tokens = [w[2] for w in kept]
    if any(t.startswith(" ") for t in tokens):
        return "".join(tokens).strip()
    return " ".join(t.strip() for t in tokens).strip()


class TableSession:
    def __init__(self, session_id: str, tuning: TableTuning, deps: TableDeps):
        self.session_id = session_id
        self.tuning = tuning
        self.deps = deps
        self.clock = deps.clock or time.monotonic
        self.started_at = self.clock()
        self.phones: dict[str, PhoneState] = {}
        self.order: list[str] = []
        self.roster: list[dict] = []
        self.candidates: list[dict] = []
        self.dictionary: list[str] = []
        self.notes = ""  # GM lobby context (campaign, characters, previous sessions)
        self.remote_opt_in = False
        self.presence = PresenceModel(tuning)
        self.segmenter = Segmenter(tuning, [], self._expected_db)
        self.identity = IdentityResolver(tuning, deps.embedding)
        self.trust = SpeakerTrust(tuning, self.clock)
        self._trust_ctx: dict[str, tuple[dict, str | None]] = {}
        self.next_slot: int | None = None
        self.batcher: Any = None
        self._batcher_made = False
        self._tick_task: asyncio.Task | None = None
        self._track_tasks: set[asyncio.Task] = set()
        self._partial_tasks: set[asyncio.Task] = set()
        self._other_tasks: set[asyncio.Task] = set()
        self._final_started: set[str] = set()
        self._finals: dict[str, dict] = {}
        self._last_text: dict[str, str] = {}
        self.activity: dict[str, float] = {}
        self.closing = False
        self.closed = False
        self.erased = False
        self.reconnect_pending = False
        self._lagging: set[str] = set()
        self._last_noise_sync = float("-inf")
        self._cal: dict | None = None
        self.calibration_results: deque[dict] = deque(maxlen=CAL_RESULTS_KEPT)
        self._trace: deque[dict] = deque(maxlen=TRACE_TICKS)
        self._trace_phones: list[str] = []
        self._tick_acc: dict | None = None
        self._speech_end_lag: deque[float] = deque(maxlen=LATENCY_HISTORY)
        self._raw_to_curated: deque[float] = deque(maxlen=LATENCY_HISTORY)
        self._pump_ms: deque[float] = deque(maxlen=LATENCY_HISTORY)   # CPU time of the tick on the loop
        self.counters: Counter = Counter()
        self.by_attribution: Counter = Counter()
        self.archive: Any = None
        self._archive_made = False
        self._archive_snapshot_at = float("-inf")

    # ============================================================== phones

    def _sync_columns(self) -> None:
        self.presence.set_phones({sid: self.phones[sid].owner for sid in self.order})
        self.segmenter.set_phones(list(self.order))

    def _ensure_archive(self) -> Any:
        if not self._archive_made and not self.erased:
            self._archive_made = True
            factory = self.deps.archive_factory
            if factory is not None and self.tuning.archive_enabled:
                try:
                    self.archive = factory(self)
                except Exception:
                    self.archive = None
                    self.counters["archive_errors"] += 1
                if self.archive is not None:
                    self._archive_meta()
        return self.archive

    def _archive_meta(self) -> None:
        if self.archive is None:
            return
        with contextlib.suppress(Exception):
            self.archive.update_meta(phones={sid: {"owner": p.owner} for sid, p in self.phones.items()},
                                     roster=self.roster, tuning=self.tuning.model_dump(), context=self.notes)

    def _archive_decision(self, record: dict) -> None:
        if self.archive is not None and self.tuning.archive_decisions:
            self.archive.decision(record)

    def add_phone(self, stream_id: str, owner_person_id: str | None) -> None:
        stream_id = str(stream_id)
        owner = str(owner_person_id) if owner_person_id else None
        phone = self.phones.get(stream_id)
        if phone is None:
            phone = PhoneState(stream_id, owner, self.tuning, self.deps.vad_factory, self.clock())
            self.phones[stream_id] = phone
            self.order.append(stream_id)
        else:  # reconnection (e.g. after a tuning change): new hello, same column
            phone.owner = owner
            phone.connected, phone.disconnected_at = True, None
            for slot in phone.ring.mark_gap():
                self._frame_metrics(phone, slot)
            phone.vad.set_mode(self.tuning.vad_mode)
            phone.vad.reset()
        phone.last_seen = self.clock()
        self.reconnect_pending = False
        self._sync_columns()
        if owner and owner not in self.presence.people:
            self.presence.set_people([*self.presence.people, owner])
        if self._ensure_archive() is not None:
            self._archive_meta()
            self.archive.gap(stream_id)

    def remove_phone(self, stream_id: str) -> None:
        """Socket closed: the column stays (masked) so a reconnection keeps the learned gains."""
        phone = self.phones.get(str(stream_id))
        if phone is None:
            return
        for slot in phone.ring.mark_gap():
            self._frame_metrics(phone, slot)
        phone.connected = False
        phone.disconnected_at = self.clock()
        if self.archive is not None:
            self.archive.gap(stream_id)

    def set_phone_muted(self, stream_id: str, muted: bool) -> None:
        phone = self.phones.get(str(stream_id))
        if phone is None or phone.muted == muted:
            return
        phone.muted = muted
        if self.archive is not None:
            self.archive.gap(stream_id)
        for slot in phone.ring.mark_gap():
            self._frame_metrics(phone, slot)
        if not muted:
            phone.vad.reset()

    def gap(self, stream_id: str) -> None:
        phone = self.phones.get(str(stream_id))
        if phone is None:
            return
        phone.gaps += 1
        if self.archive is not None:
            self.archive.gap(stream_id)
        for slot in phone.ring.mark_gap():
            self._frame_metrics(phone, slot)
        phone.vad.reset()

    def _frame_metrics(self, phone: PhoneState, slot: int) -> None:
        raw = phone.ring.frame(slot)
        if raw is None:
            return
        audio = raw.astype(np.float32) / 32768.0
        level_arr, clip_arr = frame_levels(audio[None, :])
        level, clip = float(level_arr[0]), float(clip_arr[0])
        noise = phone.noise.push(level)
        prob = phone.vad.probability(audio, level, noise, self.tuning.energy_vad_db)
        phone.ring.set_metrics(slot, level, level - noise, prob, clip)
        phone.level_db, phone.snr_db, phone.vad_prob = level, level - noise, prob
        phone.clipping = 0.98 * phone.clipping + 0.02 * clip

    def ingest(self, stream_id: str, sample_index: int, session_ms: float, pcm: bytes) -> None:
        if self.closed or self.erased:
            return
        phone = self.phones.get(str(stream_id))
        if phone is None:
            self.add_phone(str(stream_id), None)
            phone = self.phones[str(stream_id)]
        if phone.muted or not phone.connected:
            return
        n = len(pcm) // 2
        if n == 0:
            return
        samples = np.frombuffer(pcm[: 2 * n], dtype="<i2")
        phone.last_seen = self.clock()
        if self.archive is not None:
            self.archive.audio(stream_id, int(sample_index), float(session_ms), pcm[: 2 * n])
        for slot in phone.ring.write(int(sample_index), float(session_ms), samples, phone.last_seen):
            self._frame_metrics(phone, slot)

    # ============================================================== people

    @property
    def people(self) -> list[str]:
        return list(self.presence.people)

    def set_people(self, *, roster: list[dict], candidates: list[dict], dictionary: list[str],
                   remote_opt_in: bool, notes: str | None = None) -> None:
        self.roster = [dict(entry) for entry in (roster or []) if isinstance(entry, dict) and entry.get("person_id")]
        for entry in self.roster:
            entry["person_id"] = str(entry["person_id"])
        self.candidates = [dict(c, person_id=str(c.get("person_id"))) for c in (candidates or []) if c.get("person_id")]
        self.dictionary = [str(word) for word in (dictionary or [])][:200]
        self.remote_opt_in = bool(remote_opt_in)
        if notes is not None:
            self.notes = str(notes)[:9000]
        self.identity.set_candidates(self.candidates)
        owners = [p.owner for p in self.phones.values() if p.owner]
        self.presence.set_people([entry["person_id"] for entry in self.roster] + owners)
        if self.batcher is not None:
            with contextlib.suppress(Exception):
                self.batcher.update_context(roster=self.roster, dictionary=self.dictionary, notes=self.notes)
        self._archive_meta()

    def set_notes(self, notes: str) -> None:
        """GM lobby context changed mid-game: next curation batches use it (cached system prompt)."""
        self.notes = str(notes or "")[:9000]
        if self.batcher is not None:
            with contextlib.suppress(Exception):
                self.batcher.update_context(roster=self.roster, dictionary=self.dictionary, notes=self.notes)
        self._archive_meta()

    def revoke_person(self, person_id: str) -> None:
        """Voiceprint consent withdrawn: drop every voice reference of that person (profiles and the
        calibration voices). The presence row (levels, not biometric) is kept for the attribution."""
        person_id = str(person_id)
        self.candidates = [c for c in self.candidates if c.get("person_id") != person_id]
        self.identity.revoke(person_id)
        self._last_text.pop(person_id, None)

    def campaign_prompt(self) -> str | None:
        """Whisper prompt of this table (also used by /internal/transcribe)."""
        mode = self.tuning.asr_prompt
        return build_prompt(mode if mode in ("campaign", "both") else "campaign",
                            names=[str(r.get("name") or "") for r in self.roster],
                            characters=[str(r.get("character") or "") for r in self.roster if r.get("character")],
                            dictionary=self.dictionary, speaker_context=None)

    def _prompt(self, person: str | None) -> str | None:
        context = self._last_text.get(person) if (person and self.tuning.asr_speaker_context) else None
        return build_prompt(self.tuning.asr_prompt, names=[str(r.get("name") or "") for r in self.roster],
                            characters=[str(r.get("character") or "") for r in self.roster if r.get("character")],
                            dictionary=self.dictionary, speaker_context=context)

    def _expected_db(self, person: str) -> dict[str, float] | None:
        if person not in self.presence.people:
            return None
        row = self.presence.effective_db()[self.presence.people.index(person)]
        return dict(zip(self.presence.phones, (float(v) for v in row), strict=True))

    # ============================================================== control

    def update_tuning(self, tuning: TableTuning) -> dict:
        old = self.tuning
        changed = sorted(changed_keys(old, tuning))
        reconnect = needs_reconnect(old, tuning)
        self.tuning = tuning
        if changed:
            self._archive_decision({"kind": "tuning", "changed": {k: getattr(tuning, k) for k in changed}})
        if not tuning.archive_enabled and self.archive is not None:
            archive, self.archive = self.archive, None   # archiving switched off: close (keep what was saved)
            with contextlib.suppress(Exception):
                archive.close(erase=False)
        elif tuning.archive_enabled and self.archive is None:
            self._archive_made = False
            self._ensure_archive()
        self.presence.update_tuning(tuning)
        self.segmenter.tuning = tuning
        self.identity.update_tuning(tuning)
        self.trust.reconfigure(tuning)
        for phone in self.phones.values():
            if "ring_seconds" in changed or "seg_max_s" in changed:
                phone.ring.resize(max(tuning.ring_seconds, tuning.seg_max_s + EXTRA_RING_S))
            if "noise_window_s" in changed:
                phone.noise.resize(tuning.noise_window_s)
            if "vad_mode" in changed:
                phone.vad.set_mode(tuning.vad_mode)
        if "presence_smoothing_frames" in changed:
            self.presence.reset_smoothing()
        if self.batcher is not None:
            with contextlib.suppress(Exception):
                self.batcher.update_tuning(tuning)
        if reconnect:
            self.reconnect_pending = True
        if not tuning.debug_trace:
            self._trace.clear()
        return {"applied": changed, "reconnect": reconnect}

    def calibration(self, op: dict) -> dict:
        kind = (op or {}).get("op")
        if kind == "start_step":
            person = str(op.get("person_id") or "")
            if not person:
                return {"ok": False, "reason": "person_id manquant"}
            if person not in self.presence.people:
                self.presence.set_people([*self.presence.people, person])
            self._cal = {"step_id": op.get("step_id"), "person_id": person, "style": op.get("style") or "player",
                         "start_slot": self.next_slot or 0, "frames": 0, "levels": [], "noise": [], "slots": []}
            return {"ok": True, "step_id": op.get("step_id"), "watermark_ms": (self.next_slot or 0) * SLOT_MS}
        if kind == "end_step":
            cal = self._cal
            if cal is None or (op.get("step_id") is not None and op.get("step_id") != cal["step_id"]):
                return {"ok": False, "reason": "aucune étape active", "speech_s": 0.0}
            self._cal = None
            result = self._finish_calibration(cal)
            self.calibration_results.append(result)
            self._archive_decision({"kind": "calibration", **{k: v for k, v in result.items() if k != "embedding"}})
            return result
        if kind == "cancel":
            self._cal = None
            return {"ok": True}
        if kind == "reset":
            person = op.get("person_id")
            person = str(person) if person else None
            self.presence.reset(person)
            self.identity.reset_styles(person)
            self.trust.reset(person)
            kept = [r for r in self.calibration_results if person is not None and r.get("person_id") != person]
            self.calibration_results = deque(kept, maxlen=CAL_RESULTS_KEPT)
            if self._cal and (person is None or self._cal["person_id"] == person):
                self._cal = None
            return {"ok": True}
        return {"ok": False, "reason": f"opération inconnue : {kind}"}

    def _finish_calibration(self, cal: dict) -> dict:
        speech_s = cal["frames"] * SLOT_MS / 1000
        base = {"step_id": cal["step_id"], "person_id": cal["person_id"], "style": cal["style"],
                "speech_s": round(speech_s, 1), "best_stream_id": None, "snr_db": None, "gains_db": {},
                "voiceprint": False}
        if speech_s < min(CAL_MIN_SPEECH_S, 0.4 * self.tuning.cal_seconds_per_style):
            return {**base, "ok": False, "reason": "pas assez de parole"}
        levels = np.array(cal["levels"], dtype=np.float64)
        noise = np.array(cal["noise"], dtype=np.float64)
        order = cal["order"]
        medians: dict[str, tuple[float, float]] = {}
        for j, sid in enumerate(order):
            ok = np.isfinite(levels[:, j]) & np.isfinite(noise[:, j])
            if ok.sum() >= max(10, 0.3 * len(levels)):
                medians[sid] = (float(np.median(levels[ok, j])), float(np.median(noise[ok, j])))
        if not medians:
            return {**base, "ok": False, "reason": "aucun téléphone exploitable"}
        best = max(medians, key=lambda sid: medians[sid][0] - medians[sid][1])
        snr = medians[best][0] - medians[best][1]
        base.update(best_stream_id=best, snr_db=round(snr, 1))
        if snr < self.tuning.presence_min_snr_db:
            return {**base, "ok": False, "reason": "niveau trop faible (rapprochez le téléphone)"}
        gains = self.presence.calibrate(cal["person_id"], medians, cal["style"])
        base["gains_db"] = gains
        phone = self.phones.get(best)
        audio = None
        if phone is not None:
            frames = [phone.ring.read(slot, slot + 1) for slot in cal["slots"] if phone.ring.has(slot)]
            if frames:
                audio = np.concatenate(frames)
        if audio is not None and len(audio) >= self.tuning.id_min_embedding_s * SAMPLE_RATE and \
                self.deps.embedding is not None:
            base["voiceprint"] = True
            self._spawn(self._store_style(cal["person_id"], cal["style"], audio), self._other_tasks)
        return {**base, "ok": True, "reason": None}

    async def _store_style(self, person: str, style: str, audio: np.ndarray) -> None:
        vector = await self.identity.embed(audio)
        del audio
        if vector is not None and not self.erased:
            self.identity.add_style(person, style, vector)

    # ============================================================== lifecycle

    def _spawn(self, coro: Awaitable, bucket: set[asyncio.Task]) -> asyncio.Task | None:
        try:
            task = asyncio.get_running_loop().create_task(coro)  # type: ignore[arg-type]
        except RuntimeError:
            with contextlib.suppress(Exception):
                coro.close()  # type: ignore[union-attr]
            return None
        bucket.add(task)
        task.add_done_callback(bucket.discard)
        return task

    def _ensure_batcher(self) -> Any:
        if not self._batcher_made:
            self._batcher_made = True
            factory = self.deps.curation_factory
            self.batcher = factory(self) if factory else None
            if self.batcher is not None:
                with contextlib.suppress(Exception):
                    self.batcher.update_context(roster=self.roster, dictionary=self.dictionary, notes=self.notes)
                self._spawn(self.batcher.start(), self._other_tasks)
        return self.batcher

    async def start(self) -> None:
        if self._tick_task is None or self._tick_task.done():
            self._ensure_batcher()
            self._tick_task = asyncio.get_running_loop().create_task(self._tick_loop())

    async def _tick_loop(self) -> None:
        while not self.closed:
            try:
                more = self.pump()
            except Exception:
                self.counters["tick_errors"] += 1
                more = False
            await asyncio.sleep(0 if more else TICK_S)

    async def flush(self) -> None:
        """Process everything received, close the open tracks, await their ASR and the curation."""
        if self.erased:
            return
        while self.pump(final=True):
            await asyncio.sleep(0)
        self._handle_closed(self.segmenter.close_all().closed)
        for task in list(self._partial_tasks):
            task.cancel()
        while self._track_tasks:
            await asyncio.gather(*list(self._track_tasks), return_exceptions=True)
        if self.batcher is not None:
            with contextlib.suppress(Exception):
                await self.batcher.flush()
        while self._other_tasks:
            await asyncio.gather(*list(self._other_tasks), return_exceptions=True)

    async def close(self, *, erase: bool, keep_archive: bool = False) -> None:
        """`keep_archive`: an erase of the transient state only (the PC lost the site), not a privacy erase."""
        if self.closed and not erase:
            return
        self.closing = True
        tick, self._tick_task = self._tick_task, None
        if tick is not None:
            tick.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await tick
        if erase:
            self.erased = True  # block every emission before awaiting anything
            with contextlib.suppress(Exception):
                self.deps.scheduler.cancel_session(self.session_id)
            tasks = [*self._track_tasks, *self._partial_tasks, *self._other_tasks]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if self.batcher is not None:
                with contextlib.suppress(Exception):
                    self.batcher.forget()
                with contextlib.suppress(Exception, asyncio.TimeoutError):
                    await asyncio.wait_for(self.batcher.close(), 2.0)
        else:
            with contextlib.suppress(Exception):
                await self.flush()
            if self.batcher is not None:
                with contextlib.suppress(Exception):
                    await self.batcher.close()
        self.closed = True
        if self.archive is not None:
            archive, self.archive = self.archive, None
            summary = None
            erase_files = erase and not keep_archive
            if not erase_files:
                with contextlib.suppress(Exception):
                    summary = {"counters": dict(self.counters), "by_attribution": dict(self.by_attribution),
                               "presence": self.presence.status(),
                               "calibration": list(self.calibration_results)}
            with contextlib.suppress(Exception):
                await asyncio.to_thread(archive.close, erase=erase_files, summary=summary)
        self._purge(full=erase)

    def erase_archive(self) -> None:
        """Privacy erase while the table keeps running (stream / person erase): drop the whole archive."""
        if self.archive is not None:
            archive, self.archive = self.archive, None
            with contextlib.suppress(Exception):
                archive.close(erase=True)

    def _purge(self, *, full: bool) -> None:
        """Audio always goes at close; with erase every derived state goes too."""
        for phone in self.phones.values():
            phone.ring.clear()
        self.segmenter.clear()
        self._cal = None
        if not full:
            return
        self.presence.clear()
        self.identity.clear()
        self.phones.clear()
        self.order.clear()
        self.roster, self.candidates, self.dictionary = [], [], []
        self.notes = ""
        self._finals.clear()
        self._final_started.clear()
        self._last_text.clear()
        self.activity.clear()
        self._trace.clear()
        self.calibration_results.clear()
        self.counters.clear()
        self.by_attribution.clear()

    # ============================================================== tick

    def _watermark(self, final: bool) -> int | None:
        reached = {sid: p.ring.reached for sid, p in self.phones.items()
                   if p.connected and not p.muted and p.ring.reached is not None}
        if not reached:
            # nobody streams: when flushing, process what the disconnected phones left
            reached = {sid: p.ring.reached for sid, p in self.phones.items() if p.ring.reached is not None}
            if not reached or not final:
                self._lagging = set()
                return None
        lead = max(reached.values())
        if final:
            self._lagging = set()
            return lead
        lag = max(1, ms_to_slots(self.tuning.max_phone_lag_ms))
        self._lagging = {sid for sid, r in reached.items() if lead - r > lag}
        return min(r for sid, r in reached.items() if sid not in self._lagging)

    def _streams_ended(self, now: float) -> bool:
        """A reply is open and no phone has streamed for the silence that normally ends one."""
        if not self.segmenter.tracks:
            return False
        last_seen = max((p.last_seen for p in self.phones.values()), default=float("-inf"))
        return now - last_seen >= self.tuning.seg_silence_ms / 1000

    def pump(self, final: bool = False) -> bool:
        """Process the complete slots up to the watermark. Returns True when more slots are pending."""
        if self.closed or self.erased:
            return False
        started = time.perf_counter()
        try:
            return self._pump(final)
        finally:
            self._pump_ms.append((time.perf_counter() - started) * 1000)

    def _pump(self, final: bool) -> bool:
        now = self.clock()
        self._purge_disconnected(now)
        if now - self._last_noise_sync >= NOISE_SYNC_S:
            self._last_noise_sync = now
            self.presence.observe_noise({sid: p.noise.value for sid, p in self.phones.items() if p.noise.ready})
        watermark = self._watermark(final)
        # Slots only advance while someone streams: once the last phone is muted or gone, the silence
        # that closes a reply never comes. Close it here, or it stays partial until somebody streams.
        idle = watermark is None and self._streams_ended(now)
        if idle:
            watermark = self._watermark(True)
        more = False
        if watermark is not None:
            if self.next_slot is None:
                firsts = [p.ring.first_slot for p in self.phones.values() if p.ring.first_slot is not None]
                self.next_slot = min(firsts) if firsts else watermark
            end = min(watermark, self.next_slot + MAX_SLOTS_PER_PUMP)
            more = end < watermark
            if end > self.next_slot:
                self._tick_acc = {"frames": 0, "level": None, "snr": None, "vad": None, "shares": Counter(),
                                  "active": set(), "decisions": []} if self.tuning.debug_trace else None
                for slot in range(self.next_slot, end):
                    self._process_slot(slot)
                self.next_slot = end
                self._record_trace()
                self._archive_snapshot(now)
        if idle and not more:
            self._handle_closed(self.segmenter.close_all().closed)
        self._schedule_partial()
        with contextlib.suppress(Exception):
            self.deps.scheduler.shed(max_backlog_ms=self.tuning.asr_max_backlog_ms)
        return more

    def _archive_snapshot(self, now: float) -> None:
        if self.archive is None or not self.tuning.archive_decisions or now - self._archive_snapshot_at < 10.0:
            return
        self._archive_snapshot_at = now
        with contextlib.suppress(Exception):
            self.archive.decision({"kind": "presence_snapshot", "t_ms": (self.next_slot or 0) * SLOT_MS,
                                   "presence": self.presence.status(), "trust": self.trust.status(),
                                   "phones": {sid: {"level_db": _finite(p.level_db), "snr_db": _finite(p.snr_db),
                                                    "connected": p.connected, "muted": p.muted, "gaps": p.gaps}
                                              for sid, p in self.phones.items()}})
            self.archive.flush()

    def _purge_disconnected(self, now: float) -> None:
        gone = [sid for sid, p in self.phones.items()
                if not p.connected and p.disconnected_at is not None and now - p.disconnected_at > DISCONNECTED_PURGE_S]
        if not gone:
            return
        for sid in gone:
            self.phones.pop(sid).ring.clear()
            self.order.remove(sid)
        self._sync_columns()

    def _process_slot(self, slot: int) -> None:
        tuning = self.tuning
        m = len(self.order)
        levels = np.full(m, np.nan, dtype=np.float32)
        snrs = np.full(m, np.nan, dtype=np.float32)
        vads = np.zeros(m, dtype=np.float32)
        speech = False
        for j, sid in enumerate(self.order):
            phone = self.phones[sid]
            if phone.muted or sid in self._lagging:
                continue
            ring = phone.ring
            idx = slot % ring.capacity
            if ring.slot_ids[idx] != slot or not ring.complete[idx] or not np.isfinite(ring.level[idx]):
                continue
            levels[j], snrs[j], vads[j] = ring.level[idx], ring.snr[idx], ring.vad[idx]
            speech |= bool(ring.vad[idx] >= phone.threshold(tuning))
        mask = np.isfinite(levels)
        cal = self._cal
        power = noise = None
        if mask.any():
            power = np.where(mask, np.power(10.0, levels.astype(np.float64) / 10.0), np.nan)
            noise = np.where(mask, np.power(10.0, (levels - snrs).astype(np.float64) / 10.0), np.nan)
        active: dict[str, dict[str | None, float]]
        if cal is not None and speech:
            active = {cal["person_id"]: {cal["person_id"]: 1.0}}
            self._calibration_frame(cal, slot, levels, snrs)
            if power is not None:
                self.presence.estimate(power, noise, mask, False)  # keeps the smoothing history
        elif not speech or power is None:
            active = {}
            if power is not None:
                self.presence.estimate(power, noise, mask, False)
                self.presence.estimate_profile(power, noise, mask, False, tuning.presence_window_frames)
        elif tuning.presence_enabled and self.presence.people:
            if tuning.presence_method == "profile":
                estimate = self.presence.estimate_profile(power, noise, mask, True, tuning.presence_window_frames)
            else:
                estimate = self.presence.estimate(power, noise, mask, True)
            active = estimate.active
            if self._tick_acc is not None:
                self._tick_acc["shares"].update(estimate.shares)
        else:
            active = {ANON: self._owner_prior(snrs)}
        out = self.segmenter.push(slot, active, levels, snrs, calibration=cal["step_id"] if cal and speech else None)
        for person in list(self.activity):
            self.activity[person] *= 1.0 - ACTIVITY_ALPHA
        for key in active:
            if key != ANON:
                self.activity[key] = self.activity.get(key, 0.0) + ACTIVITY_ALPHA
        acc = self._tick_acc
        if acc is not None:
            acc["frames"] += 1
            acc["level"] = levels if acc["level"] is None else np.fmax(acc["level"], levels)
            acc["snr"] = snrs if acc["snr"] is None else np.fmax(acc["snr"], snrs)
            acc["vad"] = vads if acc["vad"] is None else np.maximum(acc["vad"], vads)
            acc["active"].update(k for k in active)
            for track in out.opened:
                acc["decisions"].append({"kind": "open", "track": track.track_id, "person": track.person_id,
                                         "slot": slot})
            if out.dropped:
                acc["decisions"].append({"kind": "drop_short", "n": out.dropped, "slot": slot})
        self.counters["dropped_short"] += out.dropped
        self._handle_closed(out.closed)

    def _owner_prior(self, snrs: np.ndarray) -> dict[str | None, float]:
        """Presence disabled: the owner of the loudest (SNR) phone gets 0.5, the rest is shared."""
        options: list[str | None] = [*self.presence.people, None]
        if not np.isfinite(snrs).any():
            return {o: 1.0 / len(options) for o in options}
        owner = self.phones[self.order[int(np.nanargmax(snrs))]].owner
        if owner is None or owner not in options:
            return {o: 1.0 / len(options) for o in options}
        rest = 0.5 / max(1, len(options) - 1)
        return {o: (0.5 if o == owner else rest) for o in options}

    def _calibration_frame(self, cal: dict, slot: int, levels: np.ndarray, snrs: np.ndarray) -> None:
        if not np.isfinite(snrs).any() or float(np.nanmax(snrs)) < self.tuning.presence_min_snr_db:
            return
        if cal["frames"] >= CAL_MAX_FRAMES:
            return
        if "order" not in cal:
            cal["order"] = list(self.order)
        if cal["order"] != self.order:  # phones changed during the step: keep the step's columns
            row_l = np.array([levels[self.order.index(s)] if s in self.order else np.nan for s in cal["order"]])
            row_s = np.array([snrs[self.order.index(s)] if s in self.order else np.nan for s in cal["order"]])
        else:
            row_l, row_s = levels.astype(np.float64), snrs.astype(np.float64)
        cal["levels"].append(row_l)
        cal["noise"].append(row_l - row_s)
        cal["slots"].append(slot)
        cal["frames"] += 1

    def _record_trace(self) -> None:
        acc, self._tick_acc = self._tick_acc, None
        if acc is None or not acc["frames"]:
            return
        for sid in self.order:
            if sid not in self._trace_phones:
                self._trace_phones.append(sid)

        def per_phone(values: np.ndarray | None, digits: int = 1) -> list[float | None]:
            out: list[float | None] = [None] * len(self._trace_phones)
            if values is None:
                return out
            for j, sid in enumerate(self.order):
                v = float(values[j])
                out[self._trace_phones.index(sid)] = round(v, digits) if np.isfinite(v) else None
            return out

        frames = acc["frames"]
        self._trace.append({
            "t_ms": (self.next_slot or 0) * SLOT_MS,
            "levels_db": per_phone(acc["level"]), "snr_db": per_phone(acc["snr"]), "vad": per_phone(acc["vad"], 2),
            "presence": {p: round(v / frames, 3) for p, v in acc["shares"].items()},
            "active": sorted(k for k in acc["active"] if k is not None),
            "open_tracks": [t.track_id for t in self.segmenter.open_tracks()],
            "lagging": sorted(self._lagging),
            "decisions": acc["decisions"],
        })

    def _trace_decision(self, decision: dict) -> None:
        if not self.tuning.debug_trace:
            return
        if self._tick_acc is not None:
            self._tick_acc["decisions"].append(decision)
        elif self._trace:
            self._trace[-1]["decisions"].append(decision)
        else:
            self._trace.append({"t_ms": (self.next_slot or 0) * SLOT_MS, "decisions": [decision]})

    # ============================================================== partials

    def _schedule_partial(self) -> None:
        tuning = self.tuning
        if tuning.asr_partials_ms <= 0 or self.next_slot is None:
            return
        tracks = [t for t in self.segmenter.open_tracks() if t.utterance_id not in self._final_started]
        if not tracks:
            return
        track = max(tracks, key=lambda t: t.last_active)
        if track.partial_running:
            return
        interval = ms_to_slots(tuning.asr_partials_ms)
        if self.next_slot - track.start_slot < interval or self.next_slot - track.last_partial_slot < interval:
            return
        with contextlib.suppress(Exception):
            if self.deps.scheduler.backlog_ms() > tuning.asr_max_backlog_ms:
                return
        best = self.segmenter.best_phone(track)
        if best is None:
            return
        pad = ms_to_slots(tuning.seg_pad_ms)
        start = max(0, track.start_slot - (pad if track.part == 1 else 0))
        end = self.next_slot
        audio = self.phones[best].ring.read(start, end)
        track.partial_running = True
        track.last_partial_slot = self.next_slot
        self._spawn(self._run_partial(track, best, start, end, audio), self._partial_tasks)

    async def _run_partial(self, track: Track, stream_id: str, start: int, end: int, audio: np.ndarray) -> None:
        tuning = self.tuning
        try:
            job = ASRJob(audio, PRIORITY_PARTIAL, self.session_id, prompt=self._prompt(track.person_id),
                         beam_size=1, temperature_fallback=False, word_timestamps=False,
                         hallucination_filter=tuning.asr_hallucination_filter, no_speech_drop=tuning.asr_no_speech_drop,
                         logprob_drop=tuning.asr_logprob_drop, label="partial")
            del audio
            try:
                result = await self.deps.scheduler.submit(job)
            except ASRDropped:
                self.counters["partials_dropped"] += 1
                return
            except Exception:
                self.counters["asr_errors"] += 1
                return
            if self.erased or track.utterance_id in self._final_started or not result.text.strip():
                return
            text = result.text
            if track.part > 1 and track.shared_slots:
                deduped = _dedupe_words(result.words, track.shared_slots * SLOT_MS / 1000)
                text = deduped if deduped is not None else text
            phone = self.phones.get(stream_id)
            if phone is None:
                return
            s0, s1 = phone.ring.sample_range(start, end)
            post = track.posterior()
            values = {
                "start_ms": float((track.start_slot + track.shared_slots) * SLOT_MS),
                "end_ms": float(max(end, track.start_slot + track.shared_slots) * SLOT_MS),
                "text": text[:MAX_TEXT], "person_id": track.person_id,
                "speaker_confidence": float(min(1.0, max(0.0, post.get(track.person_id, 0.0)))),
                "sources": [{"stream_id": stream_id, "source_start_sample": s0, "source_end_sample": s1,
                             "snr_estimate": None, "is_primary": True}],
                "primary_stream_id": stream_id, "model_id": str(result.model_id)[:200],
                "overlap": bool(track.overlap_frames), "needs_review": True,
                "metadata": {"pipeline": "table", "attribution": "presence", "track_id": track.track_id},
            }
            track.partial_emitted = True
            await self._emit("utterance.partial", track.utterance_id, values)
            self.counters["partials"] += 1
        finally:
            track.partial_running = False

    # ============================================================== finals

    def _handle_closed(self, closed: list[ClosedTrack]) -> None:
        for track in closed:
            if track.best_stream_id is None:
                self.counters["dropped_no_phone"] += 1
                continue
            self._final_started.add(track.utterance_id)
            jobs = self._prepare_jobs(track)
            self._trace_decision({"kind": "close", "track": track.track_id, "utterance": track.utterance_id,
                                  "person": track.person_id, "part": track.part, "best": track.best_stream_id,
                                  "alts": track.alt_stream_ids, "overlap": track.overlap,
                                  "dur_ms": (track.end_slot - track.start_slot) * SLOT_MS})
            self._spawn(self._finalize(track, jobs), self._track_tasks)

    def _prepare_jobs(self, track: ClosedTrack) -> list[tuple[str, np.ndarray, int, int]]:
        """Copy the audio of every phone to transcribe now (the ring keeps moving)."""
        out = []
        for sid in [track.best_stream_id, *track.alt_stream_ids]:
            phone = self.phones.get(sid) if sid else None
            if phone is None:
                continue
            end = min(track.audio_end_slot, phone.ring.reached or track.audio_end_slot)
            end = max(end, track.end_slot)
            out.append((sid, phone.ring.read(track.audio_start_slot, end), *phone.ring.sample_range(
                track.audio_start_slot, end)))
        return out

    async def _finalize(self, track: ClosedTrack, jobs: list[tuple[str, np.ndarray, int, int]]) -> None:
        tuning = self.tuning
        best_phone = self.phones.get(track.best_stream_id or "")
        speech_end_at = best_phone.ring.arrival_of(track.end_slot - 1) if best_phone else None
        person_hint = track.person_id
        prompt = self._prompt(person_hint)
        split_tail = track.part > 1 and track.shared_slots > 0
        submissions = []
        for i, (_sid, audio, _, _) in enumerate(jobs):
            job = ASRJob(audio, PRIORITY_FINAL if i == 0 else PRIORITY_ALTERNATIVE, self.session_id, prompt=prompt,
                         beam_size=tuning.asr_beam_size, temperature_fallback=tuning.asr_temperature_fallback,
                         word_timestamps=split_tail, hallucination_filter=tuning.asr_hallucination_filter,
                         no_speech_drop=tuning.asr_no_speech_drop, logprob_drop=tuning.asr_logprob_drop,
                         label="final" if i == 0 else "alt")
            submissions.append(self.deps.scheduler.submit(job))
        embed_audio = jobs[0][1] if jobs else None
        want_embedding = (embed_audio is not None and not track.overlap and track.calibration is None
                          and track.speech_frames * SLOT_MS / 1000 >= tuning.id_min_embedding_s
                          and self.deps.embedding is not None)
        embed_task = asyncio.ensure_future(self.identity.embed(embed_audio)) if want_embedding else None
        try:
            results = await asyncio.gather(*submissions, return_exceptions=True)
            vector = await embed_task if embed_task is not None else None
        except asyncio.CancelledError:
            if embed_task is not None:
                embed_task.cancel()
            raise
        finally:
            del embed_audio
        if self.erased:
            return
        jobs_meta = [(sid, s0, s1, float(np.mean(np.abs(audio) >= 0.99)) if len(audio) else 0.0)
                     for sid, audio, s0, s1 in jobs]
        jobs.clear()
        stats = {p.stream_id: p for p in track.phones}
        alternatives: list[Alternative] = []
        transcribed: list[tuple[str, int, int, float, Any]] = []
        queue_ms = run_ms = None
        for (sid, s0, s1, clip), result in zip(jobs_meta, results, strict=True):
            if isinstance(result, ASRDropped):
                self.counters["asr_dropped"] += 1
                continue
            if isinstance(result, BaseException):
                self.counters["asr_errors"] += 1
                continue
            text = result.text or ""
            if split_tail and text:
                deduped = _dedupe_words(result.words, track.shared_slots * SLOT_MS / 1000)
                text = deduped if deduped is not None else text
            stat = stats.get(sid)
            level = float(stat.level_db) if stat and np.isfinite(stat.level_db) else -100.0
            snr = float(stat.snr_db) if stat and np.isfinite(stat.snr_db) else 0.0
            alternatives.append(Alternative(sid, text.strip()[:MAX_TEXT], level, snr, _finite(result.avg_logprob),
                                            _finite(result.no_speech_prob), result.filtered))
            transcribed.append((sid, s0, s1, clip, result))
            if result.filtered:
                self.counters["filtered"] += 1
            if queue_ms is None:
                queue_ms, run_ms = result.queue_ms, result.run_ms
        if not transcribed:
            return
        decision = self._decide(track, vector)
        del vector
        usable = [a for a in alternatives if a.text and not a.filtered]
        chosen: Alternative | None = None
        if decision.person_id and usable:
            owned = [a for a in usable if self.phones.get(a.stream_id) and
                     self.phones[a.stream_id].owner == decision.person_id]
            chosen = owned[0] if owned else None
        if chosen is None and usable:
            chosen = max(usable, key=lambda a: a.avg_logprob if a.avg_logprob is not None else -1e9)
        if chosen is None and not track.partial_emitted:
            self.counters["empty_tracks"] += 1
            return  # nothing to show (filtered / silent), no partial to resolve
        primary = chosen.stream_id if chosen else transcribed[0][0]
        primary_result = next(r for sid, _, _, _, r in transcribed if sid == primary)
        text = chosen.text if chosen else ""
        sources = []
        for sid, s0, s1, clip, _ in transcribed[:MAX_SOURCES]:
            stat = stats.get(sid)
            sources.append({"stream_id": sid, "source_start_sample": int(max(0, s0)),
                            "source_end_sample": int(max(s0, s1, 0)),
                            "snr_estimate": round(float(stat.snr_db), 2) if stat and np.isfinite(stat.snr_db) else None,
                            "clipping": float(min(1.0, max(0.0, clip))),
                            "speaker_confidence": float(min(1.0, max(0.0, decision.confidence))),
                            "is_primary": sid == primary})
        start_ms = float((track.start_slot + track.shared_slots) * SLOT_MS)
        end_ms = float(max(track.end_slot * SLOT_MS, start_ms))
        lag = (self.clock() - speech_end_at) * 1000 if speech_end_at is not None else None
        metadata: dict[str, Any] = {
            "pipeline": "table", "attribution": decision.source, "track_id": track.track_id,
            "alternatives": [a.as_dict() for a in alternatives],
            "speakers": [c.as_dict() for c in decision.speakers],
            "timing": {"speech_end_lag_ms": round(lag, 1) if lag is not None else None,
                       "asr_queue_ms": round(float(queue_ms or 0.0), 1), "asr_run_ms": round(float(run_ms or 0.0), 1)},
        }
        if track.split:
            metadata["split"] = {"part": track.part, "of_track": track.track_id, "last": track.last_part}
        if track.person_id is None:
            metadata["anonymous"] = True
        values = {
            "start_ms": start_ms, "end_ms": end_ms, "text": text[:MAX_TEXT], "person_id": decision.person_id,
            "speaker_confidence": float(min(1.0, max(0.0, decision.confidence))), "overlap": bool(track.overlap),
            "sources": sources, "primary_stream_id": primary, "needs_review": True,
            "model_id": str(primary_result.model_id)[:200], "timing_precision": "segment", "metadata": metadata,
        }
        if self.erased:
            return
        await self._emit("utterance.final", track.utterance_id, values)
        created = self.clock()
        if lag is not None:
            self._speech_end_lag.append(lag)
        self.counters["utterances"] += 1
        self.counters["overlaps"] += bool(track.overlap)
        self.counters["anonymous"] += track.person_id is None
        self.by_attribution[decision.source if decision.person_id else "none"] += 1
        speaker_values = {"person_id": decision.person_id, "start_ms": start_ms, "end_ms": end_ms,
                          "speaker_confidence": values["speaker_confidence"],
                          "metadata": {"stream_id": primary, "pipeline": "table", "attribution": decision.source,
                                       "utterance_id": track.utterance_id}}
        if decision.person_id:
            await self._emit("speaker.identified", None, speaker_values)
        else:
            speaker_values.pop("person_id")
            await self._emit("speaker.uncertain", None, speaker_values)
        if decision.person_id and text:
            self._last_text[decision.person_id] = text[-300:]
        self._learn(track, decision)
        if not text or self.erased:
            return
        revision = int(self.deps.next_revision_peek(track.utterance_id))
        self._remember_final(track.utterance_id, revision, values, created)
        item = CurationItem(track.utterance_id, revision, start_ms, end_ms, text, alternatives, decision.speakers,
                            decision.person_id, bool(track.overlap), created, final_values=values)
        batcher = self._ensure_batcher()
        if batcher is not None:
            batcher.add(item)
        elif self.deps.classify_fallback is not None:
            self._spawn(self._fallback(item), self._other_tasks)

    def _decide(self, track: ClosedTrack, vector: np.ndarray | None) -> IdentityDecision:
        if track.calibration is not None and track.person_id:
            if self.tuning.trust_enabled and not track.overlap:
                with contextlib.suppress(Exception):
                    obs, _ = self.presence.profile_distances(track.levels_for_learning())
                    self.trust.observe(person=track.person_id, obs=obs, voice_person=None, profile_person=None,
                                       calibration=True)
            return IdentityDecision(track.person_id, 0.95, "calibration",
                                    [SpeakerCandidate(track.person_id, 0.95, "calibration")])
        source = "presence" if self.tuning.presence_enabled else "owner"
        posterior = dict(track.posterior)
        frame_posterior = dict(posterior)
        profile: dict = {}
        if self.tuning.presence_enabled and not track.overlap:
            # utterance-level profile (median levels of the whole track vs each person's row): far more
            # robust than the mean of 20 ms frame posteriors, which flicker between neighbours
            obs, row_dist = self.presence.profile_distances(track.levels_for_learning())
            dist = self.trust.distances(obs, row_dist) if self.tuning.trust_enabled else row_dist
            profile = self.presence.posterior_from_distances(dist, self.tuning.presence_profile_temp_db)
            if profile:
                top = max(profile, key=profile.get)
                self._trust_ctx[track.utterance_id] = (obs, top if profile[top] >= TRUST_PROFILE_CLEAR else None)
                while len(self._trust_ctx) > 64:
                    self._trust_ctx.pop(next(iter(self._trust_ctx)))
                posterior = {k: (1.0 - PROFILE_WEIGHT) * posterior.get(k, 0.0) + PROFILE_WEIGHT * profile.get(k, 0.0)
                             for k in {*posterior, *profile}}
                self._trace_decision({"kind": "profile", "utterance": track.utterance_id,
                                      "top": max(profile, key=profile.get), "p": round(max(profile.values()), 3)})
        decision = self.identity.decide(posterior, vector, self.people, presence_source=source)
        if self.archive is not None and self.tuning.archive_decisions:
            with contextlib.suppress(Exception):
                self._archive_decision({
                    "kind": "identity", "utterance_id": track.utterance_id, "start_ms": track.start_ms,
                    "end_ms": track.end_ms, "overlap": track.overlap, "speech_frames": track.speech_frames,
                    "best_stream_id": track.best_stream_id, "alt_stream_ids": track.alt_stream_ids,
                    "phones": [{"stream_id": p.stream_id, "level_db": round(p.level_db, 1), "snr_db": round(p.snr_db, 1),
                                "coverage": round(p.coverage, 2)} for p in track.phones],
                    "frame_posterior": {str(k): round(float(v), 4) for k, v in frame_posterior.items()},
                    "profile_posterior": {str(k): round(float(v), 4) for k, v in profile.items()},
                    "voice_scores": {str(k): round(float(v), 4) for k, v in self.identity.voice_scores(vector).items()},
                    "decision": {"person_id": decision.person_id, "confidence": round(decision.confidence, 4),
                                 "source": decision.source, "voiceprint_person": decision.voiceprint_person,
                                 "voice_score": round(decision.voice_score, 4),
                                 "voice_margin": round(decision.voice_margin, 4), "embedded": decision.embedded},
                })
        self._trace_decision({"kind": "identity", "utterance": track.utterance_id, "person": decision.person_id,
                              "confidence": round(decision.confidence, 3), "source": decision.source,
                              "voice_score": round(decision.voice_score, 3), "embedded": decision.embedded})
        return decision

    def _learn(self, track: ClosedTrack, decision: IdentityDecision) -> None:
        tuning = self.tuning
        person = decision.person_id
        ctx = self._trust_ctx.pop(track.utterance_id, None)
        if tuning.trust_enabled and ctx is not None and track.calibration is None:
            outcome = self.trust.observe(person=person, obs=ctx[0], voice_person=decision.voiceprint_person,
                                         profile_person=ctx[1], overlap=track.overlap)
            self.counters[f"trust_{outcome}"] += 1
            self._archive_decision({"kind": "trust", "utterance_id": track.utterance_id, "person_id": person,
                                    "outcome": outcome, "profile_person": ctx[1],
                                    "voice_person": decision.voiceprint_person})
        if person is None or track.overlap or track.calibration is not None or not tuning.presence_enabled:
            return
        confident = decision.confidence >= tuning.presence_learn_min_conf
        if decision.source == "voiceprint" or (decision.voiceprint_person == person and not confident):
            if not (tuning.id_learn_from_voiceprint and decision.voiceprint_person == person):
                return
        elif not confident:
            return
        voice_confirmed = decision.voiceprint_person == person and decision.embedded
        if self.presence.learn(person, track.levels_for_learning(), track.speech_frames,
                               voice_confirmed=voice_confirmed):
            self.counters["presence_learned"] += 1

    def _remember_final(self, utterance_id: str, revision: int, values: dict, created: float) -> None:
        self._finals.pop(utterance_id, None)
        self._finals[utterance_id] = {"revision": revision, "values": values, "created": created}
        while len(self._finals) > FINALS_KEPT:
            self._finals.pop(next(iter(self._finals)))

    async def _fallback(self, item: CurationItem) -> None:
        try:
            result = await self.deps.classify_fallback(item)  # type: ignore[misc]
        except Exception:
            self.counters["curation_fallback_errors"] += 1
            return
        if result is not None:
            await self.publish_curation(result)

    async def publish_curation(self, result: CurationResult) -> None:
        if self.erased:
            return
        if int(self.deps.next_revision_peek(result.utterance_id)) != int(result.source_revision):
            self.counters["curation_stale"] += 1
            return
        final = self._finals.get(result.utterance_id)
        if final is None or final["revision"] != result.source_revision:
            self.counters["curation_stale"] += 1
            return
        values = dict(final["values"])
        metadata = dict(values.get("metadata") or {})
        speakers = {c.get("person_id"): c for c in metadata.get("speakers", [])}
        person = values.get("person_id")
        changed = bool(result.speaker_changed) and result.person_id != person and result.person_id in speakers
        if changed:
            person = result.person_id
            values["person_id"] = person
            values["speaker_confidence"] = float(min(1.0, max(0.0, speakers[person].get("probability", 0.0))))
            metadata["attribution_before_curation"] = metadata.get("attribution")
            metadata["attribution"] = "curation"
        latency = (self.clock() - final["created"]) * 1000
        self._raw_to_curated.append(latency)
        needs_review = bool(result.needs_review or person is None or values.get("overlap")
                            or values.get("speaker_confidence", 0.0) < self.tuning.presence_learn_min_conf)
        try:
            category = Category(result.category).value
        except ValueError:
            category = Category.UNKNOWN.value
        metadata["curation"] = {"model": str(result.model_id)[:200], "speaker_changed": changed,
                                "discard": bool(result.discard), "latency_ms": round(latency, 1)}
        values["metadata"] = metadata
        values["needs_review"] = needs_review
        values["model_id"] = str(result.model_id)[:200]
        values["interpretation"] = {
            "clean_text": str(result.clean_text or "")[:MAX_TEXT], "category": category,
            "category_confidence": float(min(1.0, max(0.0, result.confidence or 0.0))),
            "needs_review": needs_review, "edits": [str(e)[:500] for e in (result.edits or [])][:100],
        }
        await self._emit("utterance.classification", result.utterance_id, values)
        self.counters["curated"] += 1
        self.counters["discarded"] += bool(result.discard)

    async def _emit(self, event_type: str, utterance_id: str | None, values: dict) -> None:
        if self.erased:
            return
        if self.archive is not None:
            self.archive.event(event_type, utterance_id, values)
        try:
            await self.deps.emit(event_type, utterance_id, values)
        except Exception:
            self.counters["emit_errors"] += 1

    # ============================================================== status / trace

    def status(self) -> dict:
        now = self.clock()
        tuning = self.tuning
        reached = {sid: p.ring.reached for sid, p in self.phones.items() if p.ring.reached is not None}
        lead = max(reached.values()) if reached else None
        phones = []
        for sid in self.order:
            p = self.phones[sid]
            lag = (lead - reached[sid]) * SLOT_MS if lead is not None and sid in reached else None
            phones.append({
                "stream_id": sid, "owner_person_id": p.owner, "connected": p.connected, "muted": p.muted,
                "level_db": round(p.level_db, 1), "noise_db": round(p.noise.value, 1), "snr_db": round(p.snr_db, 1),
                "speech": bool(p.vad_prob >= p.threshold(tuning)) and p.connected and not p.muted,
                "lag_ms": lag, "lagging": sid in self._lagging, "gaps": p.gaps + p.ring.discontinuities,
                "clipping": round(p.clipping, 4), "vad_mode": p.vad.mode,
            })
        speaking = {t.person_id for t in self.segmenter.open_tracks() if t.person_id}
        roster = {r["person_id"]: r for r in self.roster}
        people = []
        for pid in self.presence.people:
            entry = roster.get(pid, {})
            calibrated = sorted(set(self.presence.calibrated.get(pid, set())) | set(self.identity.styles(pid)))
            people.append({"person_id": pid, "name": entry.get("name"), "character": entry.get("character"),
                           "role": entry.get("role") or "player", "calibrated": calibrated,
                           "voiceprint": self.identity.has_voiceprint(pid),
                           "activity": round(min(1.0, self.activity.get(pid, 0.0)), 3), "speaking": pid in speaking})
        tracks = []
        for t in self.segmenter.open_tracks():
            ranked = self.segmenter.rank_phones(t)
            tracks.append({"track_id": t.track_id, "person_id": t.person_id, "start_ms": t.start_slot * SLOT_MS,
                           "duration_ms": (t.end_slot - t.start_slot) * SLOT_MS,
                           "best_stream_id": ranked[0].stream_id if ranked else None,
                           "alt_stream_ids": [s.stream_id for s in ranked[1:max(1, tuning.asr_streams)]
                                              if ranked[0].snr_db - s.snr_db <= tuning.asr_alt_max_gap_db],
                           "overlap": t.overlap_frames > 0, "part": t.part})
        try:
            asr = dict(self.deps.scheduler.metrics())
        except Exception:
            asr = {}
        with contextlib.suppress(Exception):
            asr["session_backlog_ms"] = round(self.deps.scheduler.backlog_ms(self.session_id))
        try:
            gpu = self.deps.scheduler.gpu()
        except Exception:
            gpu = None
        curation = None
        if self.batcher is not None:
            with contextlib.suppress(Exception):
                curation = self.batcher.metrics()
        if curation is None:
            curation = {"mode": tuning.cur_mode if self.batcher is not None else "fallback", "tier": tuning.cur_tier,
                        "model": None, "pending": len(self._other_tasks), "in_flight": bool(self._other_tasks),
                        "batches": 0, "items": self.counters["curated"], "failures":
                        self.counters["curation_fallback_errors"], "input_tokens": 0, "output_tokens": 0,
                        "cost_usd": 0.0, "cost_usd_per_hour": 0.0, "paused_budget": False,
                        "latency_ms_p50": _percentile(self._raw_to_curated, 50), "speaker_changes": 0,
                        "discarded": self.counters["discarded"], "last_error": None}
        cal = self._cal
        return {
            "session_id": self.session_id, "pipeline": "table", "uptime_s": round(now - self.started_at, 1),
            "watermark_ms": (self.next_slot or 0) * SLOT_MS,
            "tuning": tuning.model_dump(), "reconnect_pending": self.reconnect_pending,
            "phones": phones, "people": people, "presence": self.presence.status(), "tracks": tracks,
            "trust": self.trust.status(), "asr": asr, "gpu": gpu,
            "latency": {"speech_end_to_raw_ms_p50": _percentile(self._speech_end_lag, 50),
                        "speech_end_to_raw_ms_p95": _percentile(self._speech_end_lag, 95),
                        "raw_to_curated_ms_p50": _percentile(self._raw_to_curated, 50),
                        "raw_to_curated_ms_p95": _percentile(self._raw_to_curated, 95),
                        "tick_cpu_ms_p50": _percentile(self._pump_ms, 50),
                        "tick_cpu_ms_p95": _percentile(self._pump_ms, 95)},
            "curation": curation,
            "counters": {**{k: int(v) for k, v in self.counters.items()},
                         "utterances": int(self.counters["utterances"]), "overlaps": int(self.counters["overlaps"]),
                         "anonymous": int(self.counters["anonymous"]), "splits": self.segmenter.splits,
                         "switches": self.segmenter.switches,
                         "by_attribution": dict(self.by_attribution)},
            "calibration": {"active": cal is not None,
                            "step": ({"step_id": cal["step_id"], "person_id": cal["person_id"], "style": cal["style"]}
                                     if cal else None),
                            "speech_s": round(cal["frames"] * SLOT_MS / 1000, 1) if cal else 0,
                            "target_s": tuning.cal_seconds_per_style, "results": list(self.calibration_results)},
            "archive": (self.archive.status() if self.archive is not None
                        else {"enabled": False, "requested": bool(tuning.archive_enabled)}),
        }

    def trace(self) -> dict:
        """Debug ring (numbers and ids only: no audio, no text, no embeddings)."""
        return {"session_id": self.session_id, "enabled": bool(self.tuning.debug_trace), "slot_ms": SLOT_MS,
                "tick_ms": int(TICK_S * 1000), "phones": list(self._trace_phones),
                "people": list(self.presence.people), "presence": self.presence.status(),
                "ticks": list(self._trace)}


__all__ = ["FRAME", "TableDeps", "TableSession"]
