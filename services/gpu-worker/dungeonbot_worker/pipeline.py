import asyncio
import contextlib
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from functools import partial
from uuid import uuid4

import numpy as np
from dungeonbot_contracts.audio import AudioPacket, PacketTracker
from dungeonbot_contracts.table_tuning import TableTuning, apply_patch, changed_keys

from .adapters.voice import match_speaker, normalize, quality
from .fusion import Fusion, TurnEvidence
from .speakers import AnonymousSpeakers
from .table.types import CurationItem, CurationResult

log = logging.getLogger(__name__)
# Table utterance ids keep their revision counter while they may still receive events
# (partial -> final -> classification). Bounded per session; ids only, never text.
TABLE_REVISION_TTL_SECONDS = 900
TABLE_REVISION_CAP = 4000
ASR_RELOAD_KEYS = {"asr_model", "asr_compute_type", "asr_concurrency"}


@dataclass
class Turn:
    utterance_id: str
    local_speaker: int
    start_sample: int
    end_sample: int
    stream: object = None
    audio: bytearray = field(default_factory=bytearray)
    speech_samples: int = 0
    last_voice_sample: int = 0
    overlap: bool = False
    person_id: str | None = None
    confidence: float = 0
    embedding: np.ndarray | None = None
    text: str = ""
    refined_speaker: int | None = None


def lenient_tuning(current, patch):
    """Hello tuning: never refuse a microphone for a bad value; invalid keys keep the current value.

    (The API validates before persisting; this only protects against version skew.)
    """
    base = current.model_dump() if current is not None else {}
    try:
        return apply_patch(base, patch)
    except ValueError:  # pydantic.ValidationError
        tuning = apply_patch(base)
        for key, value in (patch or {}).items():
            if key in TableTuning.model_fields:
                with contextlib.suppress(ValueError):
                    setattr(tuning, key, value)  # validate_assignment=True
        log.warning("Invalid table tuning keys ignored in hello")
        return tuning


class SessionPipeline:
    def __init__(self, config, asr, diar, embedding, vad_factory, classifier, delivery, scheduler=None,
                 table_factory=None):
        self.config, self.asr, self.diar, self.embedding = config, asr, diar, embedding
        self.vad_factory, self.classifier, self.delivery = vad_factory, classifier, delivery
        self.streams = {}
        self.fusions = {}
        self.revisions = {}
        self.lock = asyncio.Lock()
        self.frames = 0
        self.gaps = 0
        self.tasks = set()
        self.task_devices = {}
        self.task_utterances = {}
        # Multi-phone table pipeline (docs/TABLE_PIPELINE.md). Without a shared ASR scheduler
        # (or with table_enabled=false) every session uses the legacy per-phone pipeline.
        self.scheduler = scheduler
        self.table_factory = table_factory  # tests: (session_id, tuning, deps) -> TableSession-like
        self.tables = {}  # session_id -> TableSession
        self.table_tunings: dict[str, TableTuning] = {}
        self.table_people = {}  # session_id -> roster / candidates / dictionary / remote_opt_in
        self.table_utterances: dict[str, OrderedDict] = {}  # session_id -> utterance_id -> last event
        self.table_close_tasks = {}
        self.pipeline_switch = {}  # session_id -> monotonic time of a legacy -> table switch request
        self.retiring = {}  # session_id -> table being flushed/closed outside self.tables (erase must reach it)
        self.table_lock = asyncio.Lock()
        self.background = set()

    def prune(self):
        active_sessions = {stream.session_id for stream in self.streams.values()}
        retained = {turn.utterance_id for stream in self.streams.values() for turn in [*stream.turns.values(), *stream.closing_turns.values()]}
        retained.update(self.task_utterances.values())
        for session_id, fusion in list(self.fusions.items()):
            fusion.prune()
            for turn in fusion.recent:
                retained.add(turn.utterance_id)
                retained.update(turn.merged_ids)
            if not fusion.recent and session_id not in active_sessions:
                self.fusions.pop(session_id, None)
        retained.update(self.table_retained())
        self.revisions = {key: value for key, value in self.revisions.items() if key in retained}

    def next_revision(self, utterance_id):
        revision = self.revisions.get(utterance_id, 0) + 1
        self.revisions[utterance_id] = revision
        return revision

    def event(self, session_id, kind, utterance_id=None, **values):
        revision = self.next_revision(utterance_id) if utterance_id else 1
        return {
            "schema_version": 1,
            "session_id": session_id,
            "event_type": kind,
            "utterance_id": utterance_id,
            "revision": revision,
            "idempotency_key": f"worker:{session_id}:{utterance_id or uuid4()}:{revision}:{kind}",
            **values,
        }

    async def open(self, hello):
        if len(self.streams) >= self.config.max_streams:
            raise RuntimeError("Maximum active microphone streams reached")
        stream_id = hello["stream_id"]
        if stream_id in self.streams:
            raise RuntimeError("Stream already connected")
        tuning = await self.table_choice(hello)
        if tuning is not None:
            return await self.open_table(hello, tuning)
        stream = DevicePipeline(self, hello)
        self.streams[stream_id] = stream
        self.fusions.setdefault(stream.session_id, Fusion(self.config)).set_owner(
            stream_id, hello.get("owner_person_id"), stream.candidates)
        return stream

    async def stop(self, session_id):
        streams = [stream for stream in self.streams.values() if stream.session_id == session_id]
        await asyncio.gather(*(stream.finish() for stream in streams))
        table = self.tables.get(session_id)
        if table is not None:
            await self.flush_table(table)
        classification_tasks = [task for task, device in list(self.task_devices.items()) if device.session_id == session_id]
        if classification_tasks:
            with contextlib.suppress(TimeoutError):
                timeout = 2 * self.config.text_service_timeout_seconds if self.config.text_processing_mode == "split" else self.config.llm_timeout_seconds
                await asyncio.wait_for(asyncio.gather(*classification_tasks), timeout + 1)
        await self.delivery.drain(8)
        return {"flushed": True}

    def revoke(self, person_id):
        for stream in self.streams.values():
            stream.candidates = [c for c in stream.candidates if c["person_id"] != person_id]
            for turn in stream.turns.values():
                if turn.person_id == person_id:
                    turn.person_id, turn.embedding, turn.confidence = None, None, 0
        for fusion in self.fusions.values():
            fusion.revoke(person_id)
        for session_id, table in self.tables.items():
            people = self.table_people.get(session_id)
            if people:
                people["candidates"] = [c for c in people["candidates"] if str(c.get("person_id")) != person_id]
            table.revoke_person(person_id)

    def refresh_person(self, person_id, candidate, session_ids):
        self.revoke(person_id)
        if candidate:
            for stream in self.streams.values():
                if stream.session_id in session_ids:
                    stream.candidates.append(candidate)
                    fusion = self.fusions.get(stream.session_id)
                    if fusion and stream.owner_person_id == person_id:
                        fusion.set_owner(stream.stream_id, person_id, stream.candidates)
        for session_id in session_ids:
            people = self.table_people.get(session_id)
            if session_id in self.tables and people:
                if candidate:
                    people["candidates"].append(candidate)
                self.push_people(session_id)

    async def erase(self, person_ids=(), stream_ids=(), session_ids=(), keep_archive=False):
        """`keep_archive`: the PC lost the site, nobody asked for an erasure, and the archive stays."""
        streams = set(stream_ids)
        sessions = set(session_ids)
        for person in person_ids:
            self.revoke(person)
        devices = [d for d in self.streams.values() if d.stream_id in streams or d.session_id in sessions]
        for device in devices:
            device.erased = True  # Block callbacks before awaiting inference/socket teardown.
        cancelled = []
        for task, device in list(self.task_devices.items()):
            if device.erased or device.session_id in sessions:
                task.cancel()
                cancelled.append(task)
        if cancelled:
            await asyncio.gather(*cancelled, return_exceptions=True)
        for device in devices:
            await device.abort()
        if getattr(self.classifier, "cloud", None) and sessions:
            self.classifier.cloud.forget(sessions)
        for session_id, fusion in list(self.fusions.items()):
            affected = session_id in sessions or any(
                any(str(source["stream_id"]) in streams for source in turn.sources)
                for turn in fusion.recent
            )
            if affected:
                for turn in fusion.recent:
                    self.revisions.pop(turn.utterance_id, None)
                self.fusions.pop(session_id, None)
        for session_id in sessions:
            await self.erase_table(session_id, keep_archive=keep_archive)
        if streams or person_ids:
            # stream / person erasure: the archive of every affected table is deleted (audio and texts mix
            # all the phones and speakers of the lobby, nothing can be kept selectively)
            for session_id, table in list(self.tables.items()) + list(self.retiring.items()):
                if session_id in sessions:
                    continue
                touched = any(str(s) in getattr(table, "phones", {}) for s in streams) or any(
                    str(p) in getattr(table, "people", []) for p in person_ids)
                if touched and hasattr(table, "erase_archive"):
                    table.erase_archive()
        root = (self.config.table_archive_dir or "").strip()
        if root and not keep_archive:
            from .table.archive import erase_archives

            await asyncio.to_thread(erase_archives, root, person_ids=person_ids, stream_ids=streams, session_ids=sessions)
        return {"erased": True}

    # --- table pipeline -----------------------------------------------------------------------------

    def table_mode(self, session_id):
        return self.tables.get(session_id) is not None

    async def table_choice(self, hello):
        """Validated TableTuning when this hello goes to the table pipeline, else None (legacy).

        The first hello of a session decides; later hellos join whatever the session runs.
        """
        if not self.config.table_enabled or self.scheduler is None:
            return None
        session_id = hello["session_id"]
        if session_id in self.tables:
            return self.table_tunings[session_id]
        switch = self.pipeline_switch.get(session_id)
        if switch is not None and time.monotonic() - switch > self.config.stream_flush_timeout_seconds:
            self.pipeline_switch.pop(session_id, None)
            switch = None
        if switch is None and any(stream.session_id == session_id for stream in self.streams.values()):
            return None  # legacy phones already connected: keep the session homogeneous
        raw = dict(hello.get("tuning") or {})
        raw.setdefault("pipeline_mode", self.config.table_default_pipeline)
        tuning = lenient_tuning(None, raw)
        return tuning if tuning.pipeline_mode == "table" else None

    def table_deps(self, session_id):
        from .table.engine import TableDeps

        return TableDeps(
            config=self.config,
            embedding=self.embedding,
            vad_factory=self.vad_factory,
            scheduler=self.scheduler,
            emit=partial(self.table_emit, session_id),
            next_revision_peek=lambda utterance_id: self.revisions.get(utterance_id, 0),
            curation_factory=partial(self.curation_factory, session_id),
            classify_fallback=partial(self.classify_fallback, session_id),
            archive_factory=partial(self.archive_factory, session_id),
        )

    def archive_factory(self, session_id, table):
        """Durable archive on this PC when TABLE_ARCHIVE_DIR is set (local host default), else None."""
        root = (self.config.table_archive_dir or "").strip()
        if not root:
            return None
        from .table.archive import SessionArchive

        tuning = table.tuning
        return SessionArchive(root, session_id, audio=bool(tuning.archive_audio), partials=True)

    async def open_table(self, hello, tuning):
        session_id, stream_id = hello["session_id"], hello["stream_id"]
        async with self.table_lock:
            table = self.tables.get(session_id)
            if table is None:
                if len(self.tables) >= self.config.max_table_sessions:
                    raise RuntimeError("Maximum active table sessions reached")
                factory = self.table_factory
                if factory is None:
                    from .table.engine import TableSession

                    factory = TableSession
                table = factory(session_id, tuning, self.table_deps(session_id))
                self.tables[session_id] = table
                self.table_tunings[session_id] = tuning
                try:
                    await table.start()
                except Exception:
                    self.tables.pop(session_id, None)
                    self.table_tunings.pop(session_id, None)
                    raise
                self.pipeline_switch.pop(session_id, None)
                self.reconfigure_for(tuning)
            else:
                self.cancel_table_close(session_id)
                # The pipeline of a live table only changes through the "tuning" control.
                incoming = {k: v for k, v in (hello.get("tuning") or {}).items() if k != "pipeline_mode"}
                if incoming:
                    # A reconnecting phone carries the lobby's persisted tuning: apply it live.
                    current = self.table_tunings[session_id]
                    updated = lenient_tuning(current, incoming)
                    if changed_keys(current, updated):
                        table.update_tuning(updated)
                        self.table_tunings[session_id] = updated
                        self.reconfigure_for(updated)
            stream = DevicePipeline(self, hello, table=table)
            table.add_phone(stream_id, hello.get("owner_person_id"))
            self.streams[stream_id] = stream
            self.merge_people(session_id, hello)
            self.push_people(session_id)
        return stream

    def merge_people(self, session_id, hello):
        """Union of what the phones of a lobby announced (rosters, consented candidates)."""
        people = self.table_people.setdefault(
            session_id, {"roster": [], "candidates": [], "dictionary": [], "remote_opt_in": False, "notes": ""})
        roster = {entry.get("person_id"): entry for entry in people["roster"] if entry.get("person_id")}
        for entry in hello.get("roster", []):
            if entry.get("person_id"):
                roster[entry["person_id"]] = entry
        people["roster"] = list(roster.values())[:60]
        candidates = {str(c["person_id"]): c for c in people["candidates"]}
        for candidate in hello.get("candidates", []):
            candidates[str(candidate["person_id"])] = candidate
        people["candidates"] = list(candidates.values())[:100]
        if hello.get("dictionary"):
            people["dictionary"] = list(hello["dictionary"])[:100]
        people["remote_opt_in"] = bool(hello.get("remote_llm_opt_in", False))
        if isinstance(hello.get("game_context"), str):
            people["notes"] = hello["game_context"][:9000]

    def push_people(self, session_id):
        table, people = self.tables.get(session_id), self.table_people.get(session_id)
        if table is None or people is None:
            return
        table.set_people(roster=people["roster"], candidates=people["candidates"],
                         dictionary=people["dictionary"], remote_opt_in=people["remote_opt_in"],
                         notes=people.get("notes", ""))

    def update_table_context(self, session_id, text):
        """Control "context": GM lobby notes for the curation prompt (kept for the next hellos too)."""
        people = self.table_people.setdefault(
            session_id, {"roster": [], "candidates": [], "dictionary": [], "remote_opt_in": False, "notes": ""})
        people["notes"] = str(text or "")[:9000]
        table = self.tables.get(session_id)
        if table is None:
            return {"stored": True, "applied": False}
        table.set_notes(people["notes"])
        return {"stored": True, "applied": True}

    async def table_emit(self, session_id, kind, utterance_id, values):
        """TableDeps.emit: revision + idempotency through event(), then durable delivery."""
        if utterance_id:
            seen = self.table_utterances.setdefault(session_id, OrderedDict())
            seen[utterance_id] = time.monotonic()
            seen.move_to_end(utterance_id)
            while len(seen) > TABLE_REVISION_CAP:
                seen.popitem(last=False)
        await self.delivery.publish(self.event(session_id, kind, utterance_id, **values))

    def table_retained(self):
        """Utterance ids of table sessions whose revision counter must survive prune()."""
        now = time.monotonic()
        retained = set()
        for session_id, seen in list(self.table_utterances.items()):
            while seen and now - next(iter(seen.values())) > TABLE_REVISION_TTL_SECONDS:
                seen.popitem(last=False)
            if not seen and session_id not in self.tables:
                self.table_utterances.pop(session_id, None)
            retained.update(seen)
        return retained

    def table_speaker(self, session_id, person_id):
        roster = (self.table_people.get(session_id) or {}).get("roster", [])
        entry = next((e for e in roster if person_id and e.get("person_id") == person_id), None)
        if not entry:
            return "Voix non identifiée"
        name = entry.get("name") or "?"
        if entry.get("character"):
            name += f" (joue {entry['character']})"
        if entry.get("role") == "gm":
            name += " [MJ]"
        return name

    def table_prompt(self, session_id):
        """Campaign Whisper prompt of a session table (push-to-talk questions), None without table."""
        if session_id not in self.tables:
            return None
        from .adapters.whisper_table import build_prompt

        people = self.table_people.get(session_id) or {}
        roster = people.get("roster", [])
        return build_prompt("campaign", names=[e["name"] for e in roster if e.get("name")],
                            characters=[e["character"] for e in roster if e.get("character")],
                            dictionary=people.get("dictionary", []), speaker_context=None)

    def curation_factory(self, session_id, table):
        """Batched cloud curation when configured; None -> the engine uses classify_fallback."""
        tuning = getattr(table, "tuning", None) or self.table_tunings.get(session_id) or TableTuning()
        cloud = getattr(self.classifier, "cloud", None)
        client = getattr(cloud, "client", None)
        if (self.config.text_processing_mode != "cloud" or tuning.cur_mode != "batch"
                or client is None or not getattr(client, "enabled", False)):
            return None
        from .curation import CurationBatcher

        batcher = CurationBatcher(session_id, client, publish=table.publish_curation, tuning=tuning)
        people = self.table_people.get(session_id)
        if people:
            batcher.update_context(roster=people["roster"], dictionary=people["dictionary"],
                                   notes=people.get("notes", ""))
        return batcher

    async def classify_fallback(self, session_id, item: CurationItem) -> CurationResult | None:
        """Per-utterance interpretation (legacy/split/cloud text processing) as a CurationResult."""
        tuning = self.table_tunings.get(session_id) or TableTuning()
        if tuning.cur_mode == "off":
            return CurationResult.fallback(item, "curation-off")
        people = self.table_people.get(session_id) or {}
        context = {"session_id": session_id, "utterance_id": item.utterance_id,
                   "source_revision": item.source_revision}
        if self.config.text_processing_mode == "cloud":
            context.update(speaker=self.table_speaker(session_id, item.person_id), roster=people.get("roster", []))
        started = time.monotonic()
        interpretation = await self.classifier.classify(
            item.text, people.get("dictionary", []), people.get("remote_opt_in", False),
            **({"context": context} if self.config.text_processing_mode in {"split", "cloud"} else {}),
        )
        if session_id not in self.tables and session_id not in self.retiring:
            return None  # erased while the text model was running
        cloud = getattr(self.classifier, "cloud", None)
        model_id = (
            cloud.client.config.fast_model if cloud else
            self.config.text_routing_model if self.config.text_processing_mode == "split" else
            self.config.llm_model if self.config.llm_provider != "disabled" else "classification-disabled"
        )
        return CurationResult(
            utterance_id=item.utterance_id,
            source_revision=item.source_revision,
            clean_text=interpretation.clean_text,
            category=getattr(interpretation.category, "value", str(interpretation.category)),
            confidence=float(interpretation.category_confidence),
            needs_review=bool(interpretation.needs_review or item.person_id is None or item.overlap),
            person_id=item.person_id,
            speaker_changed=False,
            discard=False,
            model_id=model_id,
            edits=list(interpretation.edits),
            latency_ms=round((time.monotonic() - started) * 1000),
        )

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.background.add(task)
        task.add_done_callback(self.background.discard)
        return task

    def reconfigure_for(self, tuning):
        """Reload the shared Whisper in the background when model/compute/concurrency changed."""
        scheduler = self.scheduler
        if scheduler is None:
            return False
        target = (tuning.asr_model, tuning.asr_compute_type, tuning.asr_concurrency)
        if target == (scheduler.model, scheduler.compute_type, scheduler.concurrency):
            return False
        self.spawn(self.reconfigure_scheduler(*target))
        return True

    async def reconfigure_scheduler(self, model, compute_type, concurrency):
        try:
            applied = await self.scheduler.reconfigure(model=model, compute_type=compute_type, concurrency=concurrency)
            if applied is False:
                log.warning("Table ASR reload refused or failed; previous model kept")
        except Exception as error:  # status shows scheduler.last_error; keep serving the old model
            log.warning("Table ASR reload failed: %s", type(error).__name__)

    async def update_table_tuning(self, session_id, patch):
        """Control "tuning": returns {applied, reconnect, ...} or None when the session has no table."""
        table = self.tables.get(session_id)
        if table is None:
            legacy = any(stream.session_id == session_id for stream in self.streams.values())
            wanted = apply_patch(patch)  # validates (422) even when nothing is applied
            if (legacy and (patch or {}).get("pipeline_mode") == "table" and wanted.pipeline_mode == "table"
                    and self.config.table_enabled and self.scheduler is not None):
                # Legacy -> table: the next hellos (after the 1012 reconnection) open the table even
                # if a legacy phone of the old generation is still finishing.
                self.pipeline_switch[session_id] = time.monotonic()
                return {"applied": ["pipeline_mode"], "reconnect": True, "reloading": False}
            return None
        current = self.table_tunings[session_id]
        updated = apply_patch(current.model_dump(), patch)
        changed = changed_keys(current, updated)
        result = dict(table.update_tuning(updated) or {})
        self.table_tunings[session_id] = updated
        result.setdefault("applied", sorted(changed))
        # Whisper model / precision / concurrency reload in the shared scheduler (status shows
        # "reloading"): they alone never justify closing the microphones.
        fields = TableTuning.model_fields
        stream_keys = {key for key in changed if not (fields[key].json_schema_extra or {}).get("live", True)}
        result["reconnect"] = bool(result.get("reconnect")) and bool(stream_keys - ASR_RELOAD_KEYS)
        result["reloading"] = self.reconfigure_for(updated)
        if updated.pipeline_mode != "table":
            # Switching back to legacy: the table is retired; reconnecting phones open legacy streams.
            result["reconnect"] = True
            self.detach_table(session_id)
        return result

    def detach_table(self, session_id):
        table = self.tables.pop(session_id, None)
        self.cancel_table_close(session_id)
        if table is not None:
            self.retiring[session_id] = table
            self.spawn(self.retire_table(session_id, table))

    async def flush_table(self, table):
        try:
            await asyncio.wait_for(table.flush(), self.config.stream_flush_timeout_seconds)
        except Exception as error:
            log.warning("Table flush failed: %s", type(error).__name__)

    async def retire_table(self, session_id, table):
        """Flush then close a table that left self.tables (idle grace elapsed or pipeline switch)."""
        deadline = time.monotonic() + self.config.stream_flush_timeout_seconds
        while any(stream.table is table for stream in self.streams.values()) and time.monotonic() < deadline:
            await asyncio.sleep(0.1)  # sockets being closed with 1012 still finish their phones
        await self.flush_table(table)
        if self.retiring.get(session_id) is not table:
            return  # erased meanwhile: erase_table closed it with erase=True
        try:
            await table.close(erase=False)
        except Exception as error:
            log.warning("Table close failed: %s", type(error).__name__)
        if self.retiring.get(session_id) is table:
            self.retiring.pop(session_id, None)
        if session_id not in self.tables:
            self.table_tunings.pop(session_id, None)
            self.table_people.pop(session_id, None)

    def table_phone_left(self, device):
        table = device.table
        with contextlib.suppress(KeyError, ValueError, RuntimeError):
            table.remove_phone(device.stream_id)
        session_id = device.session_id
        if self.tables.get(session_id) is table and not any(
            stream.table is table for stream in self.streams.values()
        ):
            self.schedule_table_close(session_id)

    def schedule_table_close(self, session_id):
        self.cancel_table_close(session_id)
        task = self.spawn(self.idle_close(session_id))
        self.table_close_tasks[session_id] = task

    def cancel_table_close(self, session_id):
        task = self.table_close_tasks.pop(session_id, None)
        if task and task is not asyncio.current_task():
            task.cancel()

    async def idle_close(self, session_id):
        # Phones reconnect (code 1012, network blips) within this grace: keep presence/identity state.
        await asyncio.sleep(self.config.table_idle_close_seconds)
        table = self.tables.get(session_id)
        if self.table_close_tasks.get(session_id) is asyncio.current_task():
            self.table_close_tasks.pop(session_id, None)
        if table is None or any(stream.table is table for stream in self.streams.values()):
            return
        self.tables.pop(session_id, None)
        self.retiring[session_id] = table
        self.spawn(self.retire_table(session_id, table))  # not cancelled by a later hello

    async def erase_table(self, session_id, keep_archive=False):
        """Erase: purge the table state (audio rings, tracks, voiceprints, curation history)."""
        tables = [t for t in (self.tables.pop(session_id, None), self.retiring.pop(session_id, None)) if t is not None]
        self.cancel_table_close(session_id)
        if self.scheduler is not None:
            self.scheduler.cancel_session(session_id)
        for table in tables:
            try:
                await (table.close(erase=True, keep_archive=True) if keep_archive else table.close(erase=True))
            except Exception as error:
                log.warning("Table erase failed: %s", type(error).__name__)
        for utterance_id in self.table_utterances.pop(session_id, {}):
            self.revisions.pop(utterance_id, None)
        self.table_tunings.pop(session_id, None)
        self.table_people.pop(session_id, None)
        self.pipeline_switch.pop(session_id, None)

    async def close_tables(self):
        """Shutdown: flush and close every table (no erase: pending events still go out)."""
        for session_id in list(self.table_close_tasks):
            self.cancel_table_close(session_id)
        tables = {**self.retiring, **self.tables}
        self.tables, self.retiring = {}, {}
        for table in tables.values():
            await self.flush_table(table)
            with contextlib.suppress(Exception):
                await table.close(erase=False)
        for task in list(self.background):
            task.cancel()

    async def finalize(self, device, turn, update):
        if device.erased:
            return
        audio = np.frombuffer(turn.audio, dtype="<i2").astype(np.float32) / 32768
        if turn.speech_samples >= self.config.minimum_embedding_seconds * 16000 and not turn.overlap:
            turn.embedding = await asyncio.to_thread(self.embedding.extract, audio)
            usable = [c for c in device.candidates if c["model_id"] == self.embedding.model_id]
            turn.person_id, turn.confidence, _ = match_speaker(
                turn.embedding, usable, self.config.speaker_min_cosine, self.config.speaker_min_margin
            )
        voiceprint_match = turn.person_id
        evidence = TurnEvidence(
            turn.utterance_id,
            device.stream_id,
            device.to_ms(turn.start_sample),
            device.to_ms(turn.end_sample),
            update.text,
            update.model_id,
            audio,
            turn.embedding,
            turn.person_id,
            turn.confidence,
            quality(audio),
            [device.source(turn)],
            turn.overlap,
            attribution="voiceprint" if turn.person_id else None,
        )
        if turn.embedding is not None and self.config.anonymous_speaker_refinement and self.config.embedding_backend != "mock":
            turn.refined_speaker, evidence.diarization = device.speakers.assign(turn.local_speaker, turn.embedding)
            evidence.sources = [device.source(turn)]
        async with self.lock:
            if device.erased:
                return
            fusion = self.fusions.setdefault(device.session_id, Fusion(self.config))
            fusion.set_owner(device.stream_id, device.owner_person_id, device.candidates)
            canonical, superseded = fusion.fuse(evidence)
            values = self.values(canonical)
            await self.delivery.publish(
                self.event(device.session_id, "utterance.final", canonical.utterance_id, **values)
            )
            for gone in ([superseded] if superseded else []) + list(fusion.absorbed):
                await self.delivery.publish(
                    self.event(
                        device.session_id,
                        "utterance.superseded",
                        gone,
                        start_ms=evidence.start_ms,
                        end_ms=evidence.end_ms,
                        metadata={"superseded_by": canonical.utterance_id},
                    )
                )
            if voiceprint_match:
                await self.delivery.publish(
                    self.event(
                        device.session_id,
                        "speaker.identified",
                        person_id=turn.person_id,
                        start_ms=evidence.start_ms,
                        end_ms=evidence.end_ms,
                        speaker_confidence=turn.confidence,
                        metadata={"stream_id": device.stream_id},
                    )
                )
            else:
                await self.delivery.publish(
                    self.event(
                        device.session_id,
                        "speaker.uncertain",
                        start_ms=evidence.start_ms,
                        end_ms=evidence.end_ms,
                        metadata={"stream_id": device.stream_id},
                    )
                )
            # Async interpretation does not hold up capture/ASR. Revision reservation guards stale cleanup.
            expected_text = canonical.text
            task = asyncio.create_task(self.interpret(device, canonical, expected_text))
            self.tasks.add(task)
            self.task_devices[task] = device
            self.task_utterances[task] = canonical.utterance_id
            task.add_done_callback(self.tasks.discard)
            task.add_done_callback(lambda done: self.task_devices.pop(done, None))
            task.add_done_callback(lambda done: self.task_utterances.pop(done, None))

    def values(self, evidence):
        return {
            "start_ms": evidence.start_ms,
            "end_ms": evidence.end_ms,
            "text": evidence.text,
            "person_id": evidence.person_id,
            "sources": evidence.sources,
            "primary_stream_id": evidence.stream_id,
            "speaker_confidence": evidence.speaker_confidence,
            "overlap": evidence.overlap,
            "needs_review": True,  # Classification is still pending.
            "model_id": evidence.model_id,
            "timing_precision": "segment",
            "metadata": {
                **({"diarization": evidence.diarization} if evidence.diarization else {}),
                **({"attribution": evidence.attribution} if evidence.attribution else {}),
            },
        }

    async def interpret(self, device, evidence, expected_text):
        context = {"session_id": device.session_id, "utterance_id": evidence.utterance_id,
                   "source_revision": self.revisions.get(evidence.utterance_id, 1)}
        if self.config.text_processing_mode == "cloud":
            context.update(speaker=device.speaker_label(evidence), roster=device.roster)
        interpretation = await self.classifier.classify(
            expected_text, device.dictionary, device.remote_opt_in,
            **({"context": context} if self.config.text_processing_mode in {"split", "cloud"} else {}),
        )
        async with self.lock:
            if device.erased or evidence.text != expected_text:
                return
            interpretation.needs_review = (
                interpretation.needs_review or evidence.person_id is None or evidence.overlap
                or evidence.attribution != "voiceprint"
            )
            values = self.values(evidence)
            values["model_id"] = (
                getattr(self.classifier, "cloud", None).client.config.fast_model if getattr(self.classifier, "cloud", None) else
                self.config.text_routing_model if self.config.text_processing_mode == "split" else
                self.config.llm_model if self.config.llm_provider != "disabled" else "classification-disabled"
            )
            await self.delivery.publish(
                self.event(
                    device.session_id,
                    "utterance.classification",
                    evidence.utterance_id,
                    interpretation=interpretation.model_dump(mode="json", exclude_none=True),
                    **values,
                )
            )


class DevicePipeline:
    def __init__(self, engine, hello, table=None):
        self.engine = engine
        # Table mode: this phone only feeds the session's TableSession (no per-phone
        # diarization / VAD / ASR); legacy mode is unchanged.
        self.table = table
        self.session_id, self.stream_id = hello["session_id"], hello["stream_id"]
        self.anchor_sample, self.anchor_ms = hello["anchor_sample"], hello["anchor_ms"]
        self.uncertainty = hello["alignment_uncertainty_ms"]
        self.sample_period_ms = hello.get("sample_period_ms", 1 / 16)
        self.candidates = hello["candidates"]
        self.owner_person_id = hello.get("owner_person_id")
        self.dictionary = hello.get("dictionary", [])
        self.roster = hello.get("roster", [])
        self.people = {entry.get("person_id"): entry for entry in self.roster if entry.get("person_id")}
        self.remote_opt_in = hello.get("remote_llm_opt_in", False)
        self.tracker = PacketTracker()
        self.diar = engine.diar.open() if table is None else None
        self.vad = engine.vad_factory() if table is None else None
        self.turns: dict[int, Turn] = {}
        self.closing_turns: dict[str, Turn] = {}
        self.offset = hello["anchor_sample"]
        self.lock = asyncio.Lock()
        self.closed = False
        self.erased = False
        self.muted = False
        self.preroll = bytearray()
        self.anchor_reset = False
        self.speakers = AnonymousSpeakers(engine.config.anonymous_speaker_match_cosine, engine.config.anonymous_speaker_separate_cosine)

    def speaker_label(self, evidence):
        entry = self.people.get(evidence.person_id) if evidence.person_id else None
        if entry:
            name = entry.get("name") or "?"
            if entry.get("character"):
                name += f" (joue {entry['character']})"
            if entry.get("role") == "gm":
                name += " [MJ]"
            return name
        local = (evidence.sources[0].get("local_speaker_id") if evidence.sources else None) or "?"
        return f"Voix non identifiée {str(evidence.stream_id)[:4]}-{local}"

    def to_ms(self, sample):
        return max(0, self.anchor_ms + (sample - self.anchor_sample) * self.sample_period_ms)

    def source(self, turn):
        return {
            "stream_id": self.stream_id,
            "local_speaker_id": str(turn.refined_speaker if turn.refined_speaker is not None else turn.local_speaker),
            "source_start_sample": turn.start_sample,
            "source_end_sample": turn.end_sample,
            "snr_estimate": quality(np.frombuffer(turn.audio, dtype="<i2").astype(np.float32) / 32768)[
                "snr_estimate"
            ]
            if turn.audio
            else None,
            "speaker_confidence": turn.confidence,
            "is_primary": True,
        }

    async def callback(self, turn, update):
        if self.erased:
            return
        turn.text = update.text
        if update.final:
            await self.engine.finalize(self, turn, update)
        else:
            values = {
                "start_ms": self.to_ms(turn.start_sample),
                "end_ms": self.to_ms(turn.end_sample),
                "text": update.text,
                "sources": [self.source(turn)],
                "primary_stream_id": self.stream_id,
                "model_id": update.model_id,
                "overlap": turn.overlap,
                "needs_review": True,
            }
            await self.engine.delivery.publish(
                self.engine.event(self.session_id, "utterance.partial", turn.utterance_id, **values)
            )

    async def feed(self, raw):
        if self.table is not None:
            return await self.feed_table(raw)
        async with self.lock:
            if self.closed or self.muted:
                return
            packet = AudioPacket.decode(raw)
            if self.anchor_reset:
                self.offset = packet.sample_index
                self.anchor_reset = False
            gap = self.tracker.observe(packet)
            if gap:
                await self.flush_turns()
                self.engine.gaps += 1
                await self.engine.delivery.publish(
                    self.engine.event(
                        self.session_id,
                        "audio.gap",
                        start_ms=self.to_ms(packet.sample_index - gap),
                        end_ms=self.to_ms(packet.sample_index),
                        metadata={"stream_id": self.stream_id, "reason": "packet_loss"},
                    )
                )
                self.diar = self.engine.diar.open()
                self.vad = self.engine.vad_factory()
                self.offset = packet.sample_index
            self.engine.frames += 1
            chunks = await asyncio.to_thread(self.diar.feed, packet.pcm)
            for chunk in chunks:
                await self.process_chunk(chunk)

    async def feed_table(self, raw):
        async with self.lock:
            if self.closed or self.muted or self.erased:
                return
            packet = AudioPacket.decode(raw)
            gap = self.tracker.observe(packet)
            if gap:
                self.engine.gaps += 1
                self.table.gap(self.stream_id)
                await self.engine.delivery.publish(
                    self.engine.event(
                        self.session_id,
                        "audio.gap",
                        start_ms=self.to_ms(packet.sample_index - gap),
                        end_ms=self.to_ms(packet.sample_index),
                        metadata={"stream_id": self.stream_id, "reason": "packet_loss"},
                    )
                )
            self.engine.frames += 1
            # Sync and cheap: the table engine buffers the PCM in its RAM ring and works on its tick.
            self.table.ingest(self.stream_id, packet.sample_index, self.to_ms(packet.sample_index), packet.pcm)

    async def process_chunk(self, chunk):
        config = self.engine.config
        # Traverse scored 10ms diarization frames. VAD is independent and stateful per stream.
        for index, probabilities in enumerate(chunk.probabilities):
            if self.erased:
                return
            audio = chunk.audio[index * 160 : (index + 1) * 160]
            if not len(audio):
                continue
            start = self.offset + chunk.start_sample + index * 160
            end = start + len(audio)
            pcm = np.clip(audio * 32768, -32768, 32767).astype("<i2").tobytes()
            speech = self.vad.probability(audio) >= config.vad_threshold
            active = list(np.flatnonzero(probabilities >= config.diar_activity_threshold)) if speech else []
            primary = int(np.argmax(probabilities)) if active else None
            overlap = len(active) > 1
            # A clear speaker switch ends the previous ASR turn before feeding the new voice.
            if primary is not None:
                for prior in list(self.turns):
                    if prior not in active:
                        await self.finish_turn(prior)
            for local in active:
                local = int(local)
                existing = self.turns.get(local)
                if local == primary and not overlap and existing is not None and existing.stream is None:
                    # A speaker who entered during overlap must receive an ASR stream
                    # once isolated. Preserve the earlier unresolved fragment separately.
                    await self.finish_turn(local)
                    self.preroll.clear()
                if local not in self.turns:
                    # Multiple simultaneous speakers: preserve all fragments. The mixed waveform
                    # has only one ASR hypothesis; secondary channels are marked unresolved.
                    turn = Turn(
                        str(uuid4()),
                        local,
                        max(self.offset, start - len(self.preroll) // 2),
                        end,
                        last_voice_sample=end,
                        overlap=overlap,
                    )
                    self.turns[local] = turn
                    turn.audio.extend(self.preroll)
                    if local == primary and not any(existing.stream for existing in self.turns.values()):
                        turn.stream = await self.engine.asr.open(
                            lambda update, t=turn: self.callback(t, update)
                        )
                        if self.preroll:
                            await turn.stream.feed(bytes(self.preroll))
                turn = self.turns[local]
                turn.last_voice_sample = end
                turn.speech_samples += len(audio)
                turn.overlap |= overlap
            for local, turn in list(self.turns.items()):
                turn.end_sample = end
                turn.audio.extend(pcm)
                if turn.stream:
                    await turn.stream.feed(pcm)
                if (
                    end - turn.last_voice_sample >= config.silence_ms * 16
                    or len(turn.audio) >= config.max_turn_seconds * 32000
                ):
                    await self.finish_turn(local)
            self.preroll.extend(pcm)
            maximum = config.speech_padding_ms * 32
            if len(self.preroll) > maximum:
                del self.preroll[: len(self.preroll) - maximum]

    async def finish_turn(self, local):
        turn = self.turns.pop(local)
        self.closing_turns[turn.utterance_id] = turn
        try:
            if turn.stream:
                await turn.stream.finish()
            else:
                # Explicit unresolved overlap fragment; no invented duplicate speech text.
                from .adapters.base import ASRUpdate

                await self.callback(turn, ASRUpdate("", True, "overlap-unresolved"))
        finally:
            if turn.stream:
                await turn.stream.close()
            turn.audio.clear()
            self.closing_turns.pop(turn.utterance_id, None)

    async def flush_turns(self):
        for local in list(self.turns):
            await self.finish_turn(local)
        self.preroll.clear()

    async def align(self, update):
        import math

        sample, stamp = update["anchor_sample"], update["anchor_ms"]
        period = update["sample_period_ms"]
        if not isinstance(sample, int) or not 0 <= sample <= 2**53 or not math.isfinite(stamp) or stamp < 0:
            raise ValueError("invalid worker anchor")
        if not 0.9995 / 16 <= period <= 1.0005 / 16:
            raise ValueError("capture drift exceeds allowed range")
        async with self.lock:
            if update["discontinuity"] and self.table is not None:
                # The table closes this phone's open material on the OLD timebase.
                self.table.gap(self.stream_id)
                self.tracker = PacketTracker()
            elif update["discontinuity"]:
                # Old ASR callbacks must finalize against the OLD timebase.
                await self.flush_turns()
                self.diar = self.engine.diar.open()
                self.vad = self.engine.vad_factory()
                self.tracker = PacketTracker()
                self.offset = sample
                self.anchor_reset = True
            self.anchor_sample, self.anchor_ms = sample, stamp
            self.sample_period_ms = period
            self.uncertainty = update["alignment_uncertainty_ms"]

    async def control(self, kind):
        if self.table is not None:
            async with self.lock:
                if kind in {"mute", "pause", "device_change"}:
                    self.muted = True
                    self.table.set_phone_muted(self.stream_id, True)
                elif kind in {"unmute", "resume"}:
                    self.muted = False
                    self.tracker = PacketTracker()  # sample indices restart after a pause
                    self.table.set_phone_muted(self.stream_id, False)
            return
        async with self.lock:
            if kind in {"mute", "pause", "device_change"}:
                await self.flush_turns()
                self.muted = True
            elif kind in {"unmute", "resume"}:
                self.muted = False
                self.tracker = PacketTracker()
                self.diar = self.engine.diar.open()
                self.offset = self.anchor_sample  # next packet reanchors below
                self.anchor_reset = True

    async def finish(self):
        if self.table is not None:
            async with self.lock:
                if self.closed:
                    return
                self.closed = True
                self.speakers.clear()
                self.engine.streams.pop(self.stream_id, None)
                # The TableSession outlives its phones for a grace period (reconnections).
                self.engine.table_phone_left(self)
            return
        async with self.lock:
            if self.closed:
                return
            chunks = await asyncio.to_thread(self.diar.feed, b"", True)
            for chunk in chunks:
                await self.process_chunk(chunk)
            await self.flush_turns()
            self.closed = True
            self.speakers.clear()
            self.engine.streams.pop(self.stream_id, None)

    async def abort(self):
        """Erase buffered material without finalizing another transcript."""
        self.erased = True
        if self.table is not None:
            async with self.lock:
                was_closed, self.closed = self.closed, True
                self.preroll.clear()
                self.candidates.clear()
                self.speakers.clear()
                self.engine.streams.pop(self.stream_id, None)
                if not was_closed:
                    self.engine.table_phone_left(self)
            return
        async with self.lock:
            self.closed = True
            for turn in [*self.turns.values(), *self.closing_turns.values()]:
                if turn.stream:
                    await turn.stream.close()
                turn.audio.clear()
                turn.embedding = None
                turn.text = ""
                self.engine.revisions.pop(turn.utterance_id, None)
            self.turns.clear()
            self.closing_turns.clear()
            self.preroll.clear()
            self.candidates.clear()
            self.speakers.clear()
            self.diar, self.vad = None, None
            self.engine.streams.pop(self.stream_id, None)


async def enroll(engine, pcm):
    audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    vad = engine.vad_factory()
    speech = []
    for offset in range(0, len(audio), 512):
        block = audio[offset : offset + 512]
        if len(block) == 512 and vad.probability(block) >= engine.config.vad_threshold:
            speech.append(block)
    speech_audio = np.concatenate(speech) if speech else np.empty(0, dtype=np.float32)
    speech_seconds = len(speech_audio) / 16000
    q = quality(audio)
    if (
        speech_seconds < 20
        or q["clipping"] > engine.config.max_clipping
        or q["rms"] < 0.005
        or q["snr_estimate"] < engine.config.min_snr_db
    ):
        return {"accepted": False, "speech_seconds": speech_seconds, "quality": q}
    diar = engine.diar.open()
    chunks = await asyncio.to_thread(diar.feed, pcm, True)
    mixed_frames = sum(
        int(np.sum(np.sum(chunk.probabilities >= engine.config.diar_activity_threshold, axis=1) > 1))
        for chunk in chunks
    )
    total_frames = sum(len(chunk.probabilities) for chunk in chunks)
    if total_frames and mixed_frames / total_frames > 0.05:
        return {"accepted": False, "speech_seconds": speech_seconds, "quality": {**q, "mixed_speech": True}}
    vectors = []
    for offset in range(0, len(speech_audio) - 5 * 16000 + 1, 5 * 16000):
        vector = await asyncio.to_thread(engine.embedding.extract, speech_audio[offset : offset + 5 * 16000])
        vectors.append(normalize(vector).tolist())
    center = normalize(np.mean(vectors, axis=0))
    dispersion = float(np.mean([1 - float(np.array(v) @ center) for v in vectors]))
    return {
        "accepted": True,
        "speech_seconds": speech_seconds,
        "embeddings": vectors,
        "model_id": engine.embedding.model_id,
        "quality": {**q, "embedding_dispersion": dispersion},
        "mode": engine.config.app_mode,
    }


async def probe_voice(engine, pcm, candidate):
    """Compare a transient sample only to its owner's consented profile."""
    audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    vad = engine.vad_factory()
    blocks = [audio[offset:offset + 512] for offset in range(0, len(audio) - 511, 512)]
    speech = [block for block in blocks if vad.probability(block) >= engine.config.vad_threshold]
    speech_audio = np.concatenate(speech) if speech else np.empty(0, dtype=np.float32)
    q = quality(audio)
    result = {"mode": engine.config.app_mode, "model_id": engine.embedding.model_id,
              "speech_seconds": len(speech_audio) / 16000, "quality": q, "score": 0.0}
    if len(speech_audio) < engine.config.minimum_embedding_seconds * 16000:
        return {**result, "status": "insufficient_speech"}
    if q["clipping"] > engine.config.max_clipping or q["rms"] < 0.005 or q["snr_estimate"] < engine.config.min_snr_db:
        return {**result, "status": "insufficient_quality"}
    chunks = await asyncio.to_thread(engine.diar.open().feed, pcm, True)
    mixed = sum(int(np.sum(np.sum(chunk.probabilities >= engine.config.diar_activity_threshold, axis=1) > 1)) for chunk in chunks)
    frames = sum(len(chunk.probabilities) for chunk in chunks)
    if frames and mixed / frames > 0.05:
        return {**result, "status": "mixed_speech"}
    vector = await asyncio.to_thread(engine.embedding.extract, speech_audio)
    person_id, score, _ = match_speaker(vector, [candidate], engine.config.speaker_min_cosine, engine.config.speaker_min_margin)
    return {**result, "status": "matched" if person_id else "unknown", "score": min(1.0, score)}
