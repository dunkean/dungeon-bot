from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

import numpy as np


@dataclass
class ASRUpdate:
    text: str
    final: bool
    model_id: str
    timing_precision: str = "segment"


class ASRStream(Protocol):
    async def feed(self, pcm: bytes) -> None: ...
    async def finish(self) -> None: ...
    async def close(self) -> None: ...


class ASRBackend(Protocol):
    model_id: str

    async def warmup(self) -> None: ...
    async def open(self, callback: Callable) -> ASRStream: ...


@dataclass
class DiarChunk:
    start_sample: int
    audio: np.ndarray
    probabilities: np.ndarray  # frame stride 10ms, N x 8


class DiarStream(Protocol):
    def feed(self, pcm: bytes, final: bool = False) -> list[DiarChunk]: ...


class EmbeddingBackend(Protocol):
    model_id: str

    def extract(self, audio: np.ndarray) -> np.ndarray: ...


class VADStream(Protocol):
    def probability(self, audio: np.ndarray) -> float: ...
