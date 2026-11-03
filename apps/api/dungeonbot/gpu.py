import ssl

import httpx

from .config import Settings


def worker_compatible(config: Settings, mode: str | None) -> bool:
    return config.app_mode != "production" or mode == "production"


def effective_health(config: Settings, health: dict) -> dict:
    if not worker_compatible(config, health.get("mode")):
        return {**health, "ready": False, "detail": "Un worker de production est requis"}
    return health


class GPUClient:
    def __init__(self, config: Settings):
        self.config = config
        self.ssl_context = ssl.create_default_context(cafile=config.gpu_ca_file)
        self.http = httpx.AsyncClient(
            base_url=config.gpu_url,
            headers={"Authorization": "Bearer " + config.service_secret},
            verify=self.ssl_context,
            timeout=config.worker_flush_timeout_seconds + 5,
            trust_env=False,
        )

    async def health(self):
        try:
            response = await self.http.get("/internal/health")
            response.raise_for_status()
            health = response.json()
            if not isinstance(health, dict):
                raise ValueError("Invalid worker health")
            return effective_health(self.config, health)
        except (httpx.HTTPError, ValueError):
            return {"ready": False, "detail": "Service GPU inaccessible", "mode": "unavailable"}

    async def control(self, data):
        response = await self.http.post("/internal/control", json=data)
        response.raise_for_status()
        return response.json()

    async def knowledge(self, data):
        response = await self.http.post("/internal/knowledge", json=data, timeout=40)
        response.raise_for_status()
        return response.json()

    async def table_status(self, session_id, trace=False):
        response = await self.http.post("/internal/table/status", json={"session_id": session_id, "trace": trace},
                                        timeout=60 if trace else 15)
        response.raise_for_status()
        return response.json()

    async def transcribe(self, pcm, session_id=None):
        """Voice rules question: PCM16 16 kHz mono (0.3-30 s) -> {text, model_id, queue_ms, run_ms, audio_s}."""
        import base64
        payload = {"pcm": base64.b64encode(pcm).decode()}
        if session_id:
            payload["session_id"] = session_id
        response = await self.http.post("/internal/transcribe", json=payload, timeout=40)
        response.raise_for_status()
        return response.json()

    async def enroll(self, pcm, person_id):
        response = await self.http.post(
            "/internal/enroll",
            content=pcm,
            headers={"Content-Type": "application/octet-stream", "X-Person-ID": person_id},
        )
        response.raise_for_status()
        return response.json()

    async def close(self):
        await self.http.aclose()

    async def probe_voice(self, pcm, candidate):
        import base64
        response = await self.http.post("/internal/voice-test", json={"pcm": base64.b64encode(pcm).decode(), "candidate": candidate})
        response.raise_for_status()
        return response.json()
