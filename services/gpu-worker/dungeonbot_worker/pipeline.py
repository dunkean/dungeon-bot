import asyncio
import contextlib
from dataclasses import dataclass, field
from uuid import uuid4

import numpy as np
from dungeonbot_contracts.audio import AudioPacket, PacketTracker

from .adapters.voice import match_speaker, normalize, quality
from .fusion import Fusion, TurnEvidence
from .speakers import AnonymousSpeakers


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


class SessionPipeline:
    def __init__(self, config, asr, diar, embedding, vad_factory, classifier, delivery):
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
        stream = DevicePipeline(self, hello)
        self.streams[stream_id] = stream
        self.fusions.setdefault(stream.session_id, Fusion(self.config)).set_owner(
            stream_id, hello.get("owner_person_id"), stream.candidates)
        return stream

    async def stop(self, session_id):
        streams = [stream for stream in self.streams.values() if stream.session_id == session_id]
        await asyncio.gather(*(stream.finish() for stream in streams))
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

    def refresh_person(self, person_id, candidate, session_ids):
        self.revoke(person_id)
        if candidate:
            for stream in self.streams.values():
                if stream.session_id in session_ids:
                    stream.candidates.append(candidate)
                    fusion = self.fusions.get(stream.session_id)
                    if fusion and stream.owner_person_id == person_id:
                        fusion.set_owner(stream.stream_id, person_id, stream.candidates)

    async def erase(self, person_ids=(), stream_ids=(), session_ids=()):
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
        return {"erased": True}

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
            if superseded:
                await self.delivery.publish(
                    self.event(
                        device.session_id,
                        "utterance.superseded",
                        superseded,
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
    def __init__(self, engine, hello):
        self.engine = engine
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
        self.diar = engine.diar.open()
        self.vad = engine.vad_factory()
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
            if update["discontinuity"]:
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
