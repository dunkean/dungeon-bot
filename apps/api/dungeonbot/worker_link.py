"""The stream towards the worker, able to outlive the phone socket that opened it.

The worker refuses a second stream of one stream id until the first has finished, and finishing can take
as long as its flush. So a phone reconnecting after a network loss does not open a new stream: it takes
over this one, through a discontinuous alignment frame that gives the worker a fresh packet tracker and
the new anchor. Nothing is flushed, so the audio is neither duplicated nor reordered.

A link left by a socket that ended unexpectedly is parked for a while, then flushed if nobody came back.
"""
import asyncio
import contextlib
import json
from dataclasses import dataclass
from time import monotonic

from .host_transport import HostSendTimeout

FRAME_SEND_TIMEOUT_SECONDS = 2
CONTROL_SEND_TIMEOUT_SECONDS = 8
# Consecutive timeouts before the link is considered lost and reopened.
MAX_SEND_TIMEOUTS = 5
FINAL_DRAIN_SECONDS = 10
# Longer than the 20 s a client can replay: past that there is no audio left to save by waiting.
LINK_GRACE_SECONDS = 25


class WorkerLink:
    def __init__(self, ws, session_id: str, capacity: int, *, mode=None, models=None):
        self.ws, self.session_id = ws, session_id
        self.mode, self.models = mode, models
        self.queue: asyncio.Queue[bytes | str] = asyncio.Queue(maxsize=capacity)
        self.muted = False  # as the worker sees it: an adopting socket has to undo this
        self.adopted = False
        self.released = asyncio.Event()
        self.expiry: asyncio.Task | None = None
        self.task = asyncio.create_task(self.sender())

    async def sender(self):
        timeouts = 0
        while True:
            item = await self.queue.get()
            limit = FRAME_SEND_TIMEOUT_SECONDS if isinstance(item, bytes) else CONTROL_SEND_TIMEOUT_SECONDS
            try:
                await asyncio.wait_for(self.ws.send(item), limit)
                timeouts = 0
            except (TimeoutError, HostSendTimeout):
                # A cancelled send may already be on the wire, so it is never sent twice: at worst this
                # frame is lost and the worker sees a sample gap. Only a link stuck for good is reopened.
                timeouts += 1
                if timeouts >= MAX_SEND_TIMEOUTS:
                    raise
            finally:
                self.queue.task_done()

    @property
    def alive(self) -> bool:
        # The worker may close the lobby streams on purpose (code 1012 after a non-live tuning change).
        return (not self.task.done() and getattr(self.ws, "closed", False) is not True
                and getattr(self.ws, "close_code", None) is None)

    def control(self, message: dict):
        """Behind the audio already queued: the order is kept and the caller never waits on the worker."""
        if self.alive:
            with contextlib.suppress(asyncio.QueueFull):
                self.queue.put_nowait(json.dumps(message))

    async def drop(self):
        self.task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self.task
        with contextlib.suppress(Exception):
            await self.ws.close()
        while not self.queue.empty():
            self.queue.get_nowait()
            self.queue.task_done()

    async def finish(self, flush_seconds: float):
        with contextlib.suppress(Exception):
            if not self.task.done():
                await asyncio.wait_for(self.queue.join(), FINAL_DRAIN_SECONDS)
            await self.ws.send(json.dumps({"type": "close"}))
            await asyncio.wait_for(self.ws.recv(), flush_seconds)
        await self.drop()


@dataclass(eq=False)
class AudioHolder:
    """The socket streaming a device right now."""
    task: asyncio.Task
    link: WorkerLink | None
    last_heard: float
    muted: bool = False
    superseded: bool = False

    @classmethod
    def now(cls, link):
        task = asyncio.current_task()
        assert task is not None  # always called from a socket handler
        return cls(task, link, monotonic())


def park(state, device_id: str, link: WorkerLink, flush_seconds: float):
    state.parked_links[device_id] = link

    async def expire():
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(link.released.wait(), LINK_GRACE_SECONDS)
        if link.adopted:
            return
        if state.parked_links.get(device_id) is link:
            del state.parked_links[device_id]
        await link.finish(flush_seconds)

    link.expiry = asyncio.create_task(expire())


def adopt(state, device_id: str) -> WorkerLink | None:
    link = state.parked_links.pop(device_id, None)
    if link is not None:
        link.adopted = True
        link.released.set()
    return link


def release_parked(state, *, device_id: str | None = None, session_id: str | None = None):
    """A deliberate end (microphone stopped, game stopped): flush now, nobody is coming back."""
    for key, link in list(state.parked_links.items()):
        if key == device_id or link.session_id == session_id:
            link.released.set()
