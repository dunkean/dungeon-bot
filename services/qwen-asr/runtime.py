import asyncio

import numpy as np
from dungeonbot_worker.adapters.base import ASRUpdate


class QwenRuntime:
    """Official qwen-asr vLLM streaming state interface; no fabricated word times."""

    def __init__(self, config):
        from qwen_asr import Qwen3ASRModel

        self.model_id = config.asr_model if config.asr_model.startswith("Qwen/") else "Qwen/Qwen3-ASR-0.6B"
        self.model = Qwen3ASRModel.LLM(
            model=self.model_id, gpu_memory_utilization=config.gpu_memory_utilization,
            max_new_tokens=64, max_model_len=config.max_model_len,
            max_num_seqs=config.max_num_seqs, enforce_eager=config.enforce_eager,
            disable_log_stats=True, mm_processor_cache_gb=0, enable_prefix_caching=False,
            limit_mm_per_prompt={"audio": 1},
        )
        self.lock = asyncio.Lock()

    async def warmup(self):
        stream = await self.open(lambda _: asyncio.sleep(0))
        await stream.feed(b"\0" * 32000)
        await stream.finish()

    async def open(self, callback):
        return QwenStream(self, callback)


class QwenStream:
    def __init__(self, backend, callback):
        self.backend, self.callback = backend, callback
        self.state = backend.model.init_streaming_state(
            unfixed_chunk_num=2, unfixed_token_num=5, chunk_size_sec=0.5
        )
        self.pending = bytearray()
        self.received_bytes = 0

    async def feed(self, pcm):
        if not pcm or len(pcm) % 2 or len(pcm) > 32000:
            raise ValueError("PCM16 frame must contain at most one second")
        self.received_bytes += len(pcm)
        if self.received_bytes > 25 * 32000:
            raise ValueError("Qwen turn exceeds 25 seconds")
        self.pending.extend(pcm)
        if len(self.pending) < 16000:
            return
        audio = np.frombuffer(self.pending, dtype="<i2").astype(np.float32) / 32768
        self.pending.clear()
        async with self.backend.lock:
            await asyncio.to_thread(self.backend.model.streaming_transcribe, audio, self.state)
        await self.callback(ASRUpdate(self.state.text, False, self.backend.model_id))

    async def finish(self):
        async with self.backend.lock:
            if self.pending:
                audio = np.frombuffer(self.pending, dtype="<i2").astype(np.float32) / 32768
                await asyncio.to_thread(self.backend.model.streaming_transcribe, audio, self.state)
            await asyncio.to_thread(self.backend.model.finish_streaming_transcribe, self.state)
        await self.callback(ASRUpdate(self.state.text, True, self.backend.model_id))
        self.pending.clear()

    async def close(self):
        self.pending.clear()
        self.state = None
