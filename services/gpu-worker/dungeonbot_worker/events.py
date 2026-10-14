import asyncio
import hashlib
import json
import ssl
from pathlib import Path
from uuid import uuid4

import httpx
from cryptography.fernet import Fernet
from dungeonbot_contracts import WorkerEvent


class EventDelivery:
    """Encrypted, bounded pending-event spool. Delete only after VM/Postgres ACK.

    This retains transcript events, never session audio/voice embeddings. Idempotency
    makes retries safe, including a crash after VM commit but before receiving ACK.
    """

    def __init__(self, config):
        self.config = config
        self.directory = Path(config.event_spool_dir)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.cipher = Fernet(config.worker_event_key.encode())
        self.queue: asyncio.Queue[Path] = asyncio.Queue(maxsize=config.event_queue_capacity)
        self.http = httpx.AsyncClient(
            base_url=config.vm_url,
            headers={"Authorization": "Bearer " + config.service_secret},
            verify=ssl.create_default_context(cafile=config.vm_ca_file),
            timeout=10,
            trust_env=False,
        )
        self.acknowledged = 0
        self.retries = 0
        self.healthy = True
        self.running = None
        self.lock = asyncio.Lock()
        self.inflight = 0

    async def start(self):
        pending = sorted(self.directory.glob("*.event"), key=lambda p: p.stat().st_mtime_ns)
        if len(pending) > self.config.event_queue_capacity:
            raise RuntimeError("Pending event spool exceeds configured capacity")
        for path in pending:
            WorkerEvent.model_validate_json(self.cipher.decrypt(path.read_bytes()))
            self.queue.put_nowait(path)
        self.inflight = len(pending)
        self.running = asyncio.create_task(self.run())

    async def publish(self, message):
        message = WorkerEvent.model_validate(message)
        name = hashlib.sha256((str(message.session_id) + ":" + message.idempotency_key).encode()).hexdigest()
        path = self.directory / (name + ".event")
        async with self.lock:
            if path.exists():
                return
            if self.inflight >= self.config.event_queue_capacity:
                self.healthy = False
                raise RuntimeError("Event spool full: pause capture until VM acknowledgements resume")
            encrypted = self.cipher.encrypt(message.model_dump_json().encode())
            temp = self.directory / (str(uuid4()) + ".tmp")
            temp.write_bytes(encrypted)
            temp.chmod(0o600)
            # Atomic rename is enough for process crashes; fsync supports power-loss durability.
            import os

            with temp.open("rb") as handle:
                os.fsync(handle.fileno())
            temp.replace(path)
            directory_fd = os.open(self.directory, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            self.inflight += 1
            self.queue.put_nowait(path)

    async def run(self):
        while True:
            path = await self.queue.get()
            attempt = 0
            while True:
                try:
                    message = json.loads(self.cipher.decrypt(path.read_bytes()))
                    response = await self.http.post("/internal/worker-events", json=message)
                    response.raise_for_status()
                    ack = response.json()
                    if ack.get("ack") != message["idempotency_key"] or not ack.get("session_seq"):
                        raise ValueError("Invalid VM event ACK")
                    path.unlink(missing_ok=True)
                    self.inflight -= 1
                    self.acknowledged += 1
                    self.healthy = True
                    self.queue.task_done()
                    break
                except (httpx.HTTPError, ValueError, OSError):
                    self.healthy = False
                    self.retries += 1
                    attempt += 1
                    await asyncio.sleep(min(10, 0.25 * 2 ** min(attempt, 6)))

    async def drain(self, timeout=8):
        await asyncio.wait_for(self.queue.join(), timeout)

    async def close(self):
        if self.running:
            self.running.cancel()
            import contextlib

            with contextlib.suppress(asyncio.CancelledError):
                await self.running
        await self.http.aclose()
