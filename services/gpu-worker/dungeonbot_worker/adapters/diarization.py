import threading

import numpy as np

from .base import DiarChunk


class NemotronBackend:
    """Official Transformers streaming processor + persistent per-stream speaker cache."""

    def __init__(self, config):
        import torch
        from transformers import AutoModelForAudioFrameClassification, AutoProcessor

        self.torch = torch
        self.model_id = config.diar_model
        self.processor = AutoProcessor.from_pretrained(self.model_id, revision=config.diar_revision)
        if not hasattr(self.processor, "set_streaming_mode"):
            raise RuntimeError(
                "Installed Transformers does not support Nemotron-3 streaming; install the pinned supported revision"
            )
        self.processor.set_streaming_mode(config.diar_streaming_mode)
        self.model = (
            AutoModelForAudioFrameClassification.from_pretrained(
                self.model_id, revision=config.diar_revision, dtype=torch.float32
            )
            .to(config.diar_device)
            .eval()
        )
        self.lock = threading.Lock()
        # Fail startup if the configured runtime cannot perform a real streaming forward.
        warmup = self.open()
        warmup.feed(np.zeros(self.processor.num_samples_first_audio_chunk, dtype="<i2").tobytes())

    def open(self):
        return NemotronStream(self)


class NemotronStream:
    def __init__(self, backend):
        self.backend = backend
        self.speaker_cache = None
        self.first = True
        self.mel_frame_idx = 0
        self.buffer = np.empty(0, dtype=np.float32)
        self.buffer_start = 0
        self.scored_samples = 0
        self.total_samples = 0

    def feed(self, pcm, final=False):
        incoming = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
        self.total_samples += len(incoming)
        self.buffer = np.concatenate((self.buffer, incoming))
        chunks = []
        processor = self.backend.processor
        while True:
            start = 0 if self.first else processor.audio_chunk_start(self.mel_frame_idx)
            required = (
                processor.num_samples_first_audio_chunk
                if self.first
                else processor.num_samples_per_audio_chunk
            )
            available = self.total_samples - start
            if available < required and not final:
                break
            if available <= 0:
                break
            is_last = final and available < required
            audio = self.buffer[
                start - self.buffer_start : start - self.buffer_start + min(available, required)
            ]
            inputs = processor(
                audio,
                sampling_rate=16000,
                is_streaming=True,
                is_first_audio_chunk=self.first,
                is_last_audio_chunk=is_last,
                return_tensors="pt",
            )
            inputs = inputs.to(self.backend.model.device, dtype=self.backend.model.dtype)
            with self.backend.lock, self.backend.torch.inference_mode():
                outputs = self.backend.model(**inputs, speaker_cache=self.speaker_cache)
                self.speaker_cache = outputs.speaker_cache
                probabilities = outputs.logits[0].float().cpu().numpy()
            # Each output frame scores 10ms, excluding trailing lookahead.
            count = min(len(probabilities) * 160, self.total_samples - self.scored_samples)
            scored_audio = self.buffer[
                self.scored_samples - self.buffer_start : self.scored_samples - self.buffer_start + count
            ].copy()
            chunks.append(DiarChunk(self.scored_samples, scored_audio, probabilities[: (count + 159) // 160]))
            self.scored_samples += count
            self.first = False
            self.mel_frame_idx += processor.num_mel_frames_per_step
            keep_from = min(processor.audio_chunk_start(self.mel_frame_idx), self.scored_samples)
            discard = max(0, keep_from - self.buffer_start)
            self.buffer = self.buffer[discard:].copy()
            self.buffer_start += discard
            if is_last:
                break
        if len(self.buffer) > 16000 * 25:
            raise RuntimeError("Nemotron stream buffer exceeded 25 seconds")
        return chunks


class MockDiarBackend:
    model_id = "DEMO-energy-diarization-no-identity"

    def open(self):
        return MockDiarStream()


class MockDiarStream:
    def __init__(self):
        self.position = 0

    def feed(self, pcm, final=False):
        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
        if not len(audio):
            return []
        probabilities = np.zeros(((len(audio) + 159) // 160, 8), dtype=np.float32)
        for i in range(len(probabilities)):
            if np.sqrt(np.mean(audio[i * 160 : (i + 1) * 160] ** 2)) > 0.01:
                probabilities[i, 0] = 0.9
        chunk = DiarChunk(self.position, audio, probabilities)
        self.position += len(audio)
        return [chunk]
