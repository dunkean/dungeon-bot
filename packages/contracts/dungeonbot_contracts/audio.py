import math
import statistics
import struct
from collections import deque
from dataclasses import dataclass

HEADER = struct.Struct("<4sBBIQ")
SAMPLE_RATE = 16000


@dataclass(frozen=True)
class AudioPacket:
    sequence: int
    sample_index: int
    pcm: bytes
    flags: int = 0

    @property
    def sample_count(self):
        return len(self.pcm) // 2

    def encode(self):
        return HEADER.pack(b"DBOT", 1, self.flags, self.sequence, self.sample_index) + self.pcm

    @classmethod
    def decode(cls, raw: bytes):
        if len(raw) < HEADER.size:
            raise ValueError("truncated header")
        magic, version, flags, sequence, sample_index = HEADER.unpack_from(raw)
        pcm = raw[HEADER.size :]
        if magic != b"DBOT" or version != 1 or flags != 0:
            raise ValueError("unsupported audio protocol")
        if len(pcm) % 2 or not 320 <= len(pcm) // 2 <= 640:
            raise ValueError("expected 20–40ms PCM16 frame")
        if sample_index > 2**53 - 640:
            raise ValueError("sample index exceeds interoperable range")
        return cls(sequence, sample_index, pcm, flags)


class PacketTracker:
    def __init__(self):
        self.last_sequence = None
        self.expected_sample = None

    def observe(self, packet):
        gap = 0
        if self.last_sequence is not None:
            step = (packet.sequence - self.last_sequence) % (2**32)
            if step == 0 or step > 2**31:
                raise ValueError("duplicate or reordered sequence")
            if packet.sample_index < self.expected_sample:
                raise ValueError("reordered samples")
            gap = packet.sample_index - self.expected_sample
            if step > 1 and gap == 0:
                raise ValueError("sequence loss without corresponding sample gap")
        self.last_sequence = packet.sequence
        self.expected_sample = packet.sample_index + packet.sample_count
        return gap


class ClockSync:
    """NTP-style offsets against server epoch and browser monotonic clock.

    Keep the lower RTT half of a short window, then use its median. Anchor drift is
    smoothed and bounded; audio ordering always follows captured sample positions.
    """

    def __init__(self):
        self.samples: deque[tuple[float, float]] = deque(maxlen=12)
        self.offset_ms = None
        self.uncertainty_ms = math.inf

    def observe(self, client_send, server_recv, server_send, client_recv):
        values = [client_send, server_recv, server_send, client_recv]
        if not all(isinstance(v, float | int) and math.isfinite(v) for v in values):
            raise ValueError("invalid sync times")
        rtt = (client_recv - client_send) - (server_send - server_recv)
        if not 0 <= rtt <= 2000 or client_recv < client_send:
            raise ValueError("invalid sync RTT")
        offset = ((server_recv - client_send) + (server_send - client_recv)) / 2
        self.samples.append((rtt, offset))
        best = sorted(self.samples)[: max(1, (len(self.samples) + 1) // 2)]
        target = statistics.median(x[1] for x in best)
        if self.offset_ms is None:
            self.offset_ms = target
        else:
            correction = max(-2, min(2, target - self.offset_ms))
            self.offset_ms += correction
        self.uncertainty_ms = max(x[0] / 2 for x in best) + max(abs(x[1] - target) for x in best)
        return self.offset_ms

    @property
    def reliable(self):
        return len(self.samples) >= 3 and self.uncertainty_ms < 250

    def server_time(self, client_ms):
        if not self.reliable or not math.isfinite(client_ms):
            raise ValueError("clock alignment unreliable")
        return client_ms + self.offset_ms
