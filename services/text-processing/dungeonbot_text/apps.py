"""Run correction and routing as separate private processes, without ML on the VM."""
import secrets
from contextlib import asynccontextmanager

from dungeonbot_contracts.privacy import configure_private_logging
from dungeonbot_contracts.text import CorrectionResult, RoutingDecision, TextRequest
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from .config import TextSettings
from .providers import CorrectionGateway, OpenJevGateway


def create_app(role, config=None, gateway=None):
    configure_private_logging()
    config = config or TextSettings()
    if len(config.service_secret) < 32:
        raise ValueError("Private text services require a service secret of at least 32 characters")
    engine = gateway or (CorrectionGateway(config) if role == "correction" else OpenJevGateway(config))

    @asynccontextmanager
    async def lifespan(app):
        yield
        await engine.close()

    app = FastAPI(title="DungeonBot — " + role, lifespan=lifespan)
    app.state.gateway = engine

    async def authenticate(request: Request):
        if not secrets.compare_digest(request.headers.get("Authorization", ""), "Bearer " + config.service_secret):
            raise HTTPException(401, "Authentification de service requise")

    @app.get("/health/live")
    async def live():
        return {"live": True}

    @app.get("/internal/health", dependencies=[Depends(authenticate)])
    async def health():
        return {"service": role, **engine.health()}

    @app.get("/health/ready", dependencies=[Depends(authenticate)])
    async def ready():
        data = {"service": role, **engine.health()}
        return JSONResponse(data, status_code=200 if data["available"] else 503)

    async def text_request(request):
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 131072:
                raise HTTPException(413, "Requête texte limitée à 128 Kio")
        try:
            return TextRequest.model_validate_json(body)
        except ValidationError:
            raise HTTPException(422, "Contrat de réplique invalide") from None

    if role == "correction":
        @app.post("/internal/correct", dependencies=[Depends(authenticate)], response_model=CorrectionResult)
        async def correct(request: Request):
            return await engine.correct(await text_request(request))
    else:
        @app.post("/internal/route", dependencies=[Depends(authenticate)], response_model=RoutingDecision)
        async def route(request: Request):
            return await engine.route(await text_request(request))
    return app


def correction_app_factory():
    return create_app("correction")


def routing_app_factory():
    return create_app("routing")
