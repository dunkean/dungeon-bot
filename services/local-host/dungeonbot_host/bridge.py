import asyncio
import contextlib
import json
from uuid import UUID, uuid4

import httpx
import websockets

# 10 s of 20 ms frames per phone: mobile networks release stalled audio in bursts, and the worker
# may pause while a model loads. Bounded, RAM only.
STREAM_QUEUE_FRAMES = 500
WORKER_SEND_TIMEOUT_SECONDS = 10


class Bridge:
    """Transport only: worker inference and site authorization stay independent."""
    def __init__(self, worker_url, worker_secret, *, demo=False):
        self.worker_url, self.demo = worker_url, demo
        self.headers = {"Authorization": "Bearer " + worker_secret}
        self.http = httpx.AsyncClient(base_url=worker_url, headers=self.headers, timeout=40, trust_env=False)
        self.socket = None
        self.session_id = None
        self.streams, self.readers, self.queues, self.writers = {}, {}, {}, {}
        self.pending = {}
        self.lock = asyncio.Lock()
        self.task = None
        self.status = "Non appairé"
        self.site = None
        self.credential = None
        self.tasks = set()
        self.dropped_frames = 0

    async def health(self):
        try:
            response = await self.http.get("/internal/health", timeout=3)
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError):
            return {"ready": False, "mode": "unavailable", "detail": "Initialisation du worker local"}
        checks = {"worker": data.get("ready") is True}
        if not self.demo:
            models = data.get("models", {})
            checks.update({name: bool(models.get(name)) and not str(models.get(name)).startswith("DEMO")
                           for name in ("asr", "diarization", "embedding", "vad")})
            classifier = data.get("classification") or {}
            checks["gpu"] = data.get("hardware", {}).get("cuda_available") is True
            provider = str(classifier.get("provider") or "")
            checks["llm"] = (provider == "local" or provider.startswith("cloud:")) and classifier.get("available") is True
            checks["inference_locale"] = not data.get("remote_llm", {}).get("enabled", False)
            checks["production"] = data.get("mode") == "production"
        data["checks"] = checks
        data["ready"] = all(checks.values())
        if not data["ready"]:
            data["detail"] = data.get("detail") or "À préparer : " + ", ".join(k for k, okay in checks.items() if not okay)
        return data

    async def send(self, message):
        async with self.lock:
            if not self.socket:
                raise httpx.ConnectError("Site déconnecté")
            async with asyncio.timeout(2):
                await self.socket.send(json.dumps(message))

    async def event(self, payload):
        if payload.get("session_id") != self.session_id or not self.socket:
            raise httpx.ConnectError("Lobby déconnecté")
        if len(self.pending) >= 32:
            raise httpx.ConnectError("File événements pleine")
        ident = str(uuid4())
        future = asyncio.get_running_loop().create_future()
        self.pending[ident] = future
        try:
            await self.send({"type": "event", "id": ident, "payload": payload})
            async with asyncio.timeout(8):
                result = await future
            if not result.get("ok"):
                raise httpx.ConnectError("Événement refusé par le site")
            return result["data"]
        finally:
            self.pending.pop(ident, None)

    async def close_stream(self, channel):
        tasks = [table.pop(channel, None) for table in (self.readers, self.writers)]
        stream = self.streams.pop(channel, None)
        self.queues.pop(channel, None)
        for task in tasks:
            if task and task is not asyncio.current_task():
                task.cancel()
        for task in tasks:
            if task and task is not asyncio.current_task():
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if stream:
            with contextlib.suppress(Exception):
                await stream.close()

    async def open_stream(self, payload):
        channel = str(UUID(payload["channel"]))
        hello = payload["hello"]
        if hello["session_id"] != self.session_id or channel in self.streams or len(self.streams) >= 32:
            raise ValueError("Flux hors lobby ou capacité dépassée")
        if not (await self.health())["ready"]:
            raise ValueError("Pile locale indisponible")
        # Remote LLM opt-in stays off on a PC host; the lobby table tuning is forwarded as is
        # (the worker validates it).
        hello = {**hello, "remote_llm_opt_in": False}
        url = self.worker_url.replace("http://", "ws://") + "/internal/audio"
        stream = await websockets.connect(url, additional_headers=self.headers, proxy=None,
                                          open_timeout=3, max_size=65536, max_queue=8)
        try:
            await stream.send(json.dumps(hello))
            ack = json.loads(await asyncio.wait_for(stream.recv(), 5))
            if ack.get("type") != "hello_ack" or (not self.demo and ack.get("mode") != "production"):
                raise ValueError("Worker rejected stream")
        except Exception:
            await stream.close()
            raise
        self.streams[channel] = stream
        self.queues[channel] = asyncio.Queue(maxsize=STREAM_QUEUE_FRAMES)

        async def reader():
            try:
                async for message in stream:
                    await self.send({"type": "stream", "channel": channel, "data": message})
            except websockets.ConnectionClosed:
                pass  # e.g. 1012 after a tuning change: reported below, the site reconnects
            finally:
                # Forward the worker close code: 1012 = tuning change, the site reconnects the phone.
                code = getattr(stream, "close_code", None)
                with contextlib.suppress(Exception):
                    await self.send({"type": "stream_closed", "channel": channel, **({"code": code} if code else {})})
                await self.close_stream(channel)

        async def writer():
            try:
                while True:
                    message = await self.queues[channel].get()
                    await asyncio.wait_for(stream.send(message), WORKER_SEND_TIMEOUT_SECONDS)
            finally:
                with contextlib.suppress(Exception):
                    await self.send({"type": "stream_closed", "channel": channel})
                await self.close_stream(channel)

        self.readers[channel] = asyncio.create_task(reader())
        self.writers[channel] = asyncio.create_task(writer())
        return ack

    async def operation(self, name, payload):
        if name == "health":
            return await self.health()
        if name == "open":
            return await self.open_stream(payload)
        paths = {"control": "/internal/control", "enroll": "/internal/enroll", "voice_test": "/internal/voice-test",
                 "assistant": "/internal/assistant", "knowledge": "/internal/knowledge",
                 "table_status": "/internal/table/status", "transcribe": "/internal/transcribe"}
        if name not in paths:
            raise ValueError("Opération interdite")
        if name == "control" and payload.get("session_id") not in {None, self.session_id}:
            raise ValueError("Commande hors lobby")
        if name in {"table_status", "transcribe"}:
            # Table status / push-to-talk questions only for the paired lobby.
            if not isinstance(payload, dict) or payload.get("session_id") != self.session_id:
                raise ValueError("Commande hors lobby")
        if name == "enroll":
            import base64

            response = await self.http.post(paths[name], content=base64.b64decode(payload["pcm"], validate=True))
        else:
            response = await self.http.post(paths[name], json=payload)
        response.raise_for_status()
        return response.json()

    async def rpc(self, message):
        try:
            result = await self.operation(message["operation"], message.get("payload"))
            await self.send({"type": "result", "id": message["id"], "ok": True, "data": result})
        except (httpx.HTTPError, ValueError, KeyError, TimeoutError, OSError, websockets.WebSocketException) as error:
            status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else 503
            await self.send({"type": "result", "id": message["id"], "ok": False, "status": status})

    def enqueue(self, channel, message):
        queue = self.queues.get(channel)
        if not queue:
            return
        # Overflow costs this phone one frame, which the worker records as a gap. It must never raise:
        # that would tear down the site link and cut every phone of the lobby.
        if queue.full():
            if isinstance(message, bytes):
                self.dropped_frames += 1
                return
            queue.get_nowait()  # a control message outranks the oldest queued frame
            self.dropped_frames += 1
        queue.put_nowait(message)

    async def serve(self, socket):
        self.socket = socket
        self.status = "Connecté au lobby"
        async for raw in socket:
            if isinstance(raw, bytes):
                if not 16 < len(raw) <= 1314:
                    raise ValueError("Trame audio invalide")
                self.enqueue(str(UUID(bytes=raw[:16])), raw[16:])
                continue
            message = json.loads(raw)
            kind = message["type"]
            if kind == "rpc":
                if len(self.tasks) >= 32:
                    raise ValueError("Trop de commandes")
                task = asyncio.create_task(self.rpc(message))
                self.tasks.add(task)
                def completed(task):
                    self.tasks.discard(task)
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        task.result()
                task.add_done_callback(completed)
            elif kind == "event_ack":
                future = self.pending.get(message.get("id"))
                if future and not future.done():
                    future.set_result(message)
            elif kind == "stream":
                if not isinstance(message.get("data"), str) or len(message["data"]) > 4096:
                    raise ValueError("Commande audio invalide")
                self.enqueue(message["channel"], message["data"])
            elif kind == "stream_close":
                await self.close_stream(message["channel"])
            else:
                raise ValueError("Message inconnu")

    async def disconnected(self):
        self.socket = None
        for future in self.pending.values():
            if not future.done():
                future.set_exception(httpx.ConnectError("Site déconnecté"))
        for task in list(self.tasks):
            task.cancel()
        for task in list(self.tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for channel in list(self.streams):
            await self.close_stream(channel)
        # A disconnected PC must retain no candidates, audio buffers or unacknowledged session
        # events. Only the session archive stays, and an erase reaches it while this PC is connected.
        if self.session_id:
            response = await self.http.post("/internal/control", json={"action": "detach", "session_id": self.session_id})
            response.raise_for_status()

    async def connect(self):
        delay = 1
        while True:
            try:
                url = self.site.replace("https://", "wss://").replace("http://", "ws://") + "/ws/v1/local-host"
                async with websockets.connect(url, additional_headers={"Authorization": "Bearer " + self.credential},
                                              proxy=None, max_size=3_000_000, max_queue=8,
                                              ping_interval=10, ping_timeout=10, open_timeout=10) as socket:
                    delay = 1
                    await self.serve(socket)
            except asyncio.CancelledError:
                raise
            except websockets.InvalidStatus as error:
                if error.response.status_code in {401, 403}:
                    self.status = "Appairage expiré ou révoqué — générez un nouveau lien"
                    return
                self.status = "Connexion refusée — reconnexion en cours"
            except (httpx.HTTPError, OSError, ValueError, KeyError, websockets.WebSocketException, asyncio.QueueFull):
                self.status = "Connexion interrompue — reconnexion en cours"
            finally:
                await self.disconnected()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 15)

    async def stop(self):
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.task
            self.task = None
        self.status = "Déconnecté"

    async def close(self):
        await self.stop()
        await self.http.aclose()
