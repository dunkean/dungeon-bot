import ssl

import httpx

from .config import Settings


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
            return response.json()
        except (httpx.HTTPError, ValueError):
            return {"ready": False, "detail": "Service GPU inaccessible", "mode": "unavailable"}

    async def control(self, data):
        response = await self.http.post("/internal/control", json=data)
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
