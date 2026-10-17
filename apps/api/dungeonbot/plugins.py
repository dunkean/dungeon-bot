"""HTTP adapter and per-session activation for the plugin API."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field, StrictBool

from .domain import append_event, lock_session, session_access
from .plugin_registry import check_routes, resolve
from .routes import DB, Actor
from .schemas import Input
from .security import secret

router = APIRouter(prefix="/api/v1")


class Activation(Input):
    expected_version: int = Field(ge=1)
    enabled: dict[str, StrictBool] = Field(max_length=50)


def guard_for(identifier):
    async def guard(request: Request, db: DB, actor: Actor):
        session_id = request.path_params.get("session_id")
        if session_id:
            # Core authorization is always checked before plugin activation.
            try:
                identifier_uuid = str(UUID(str(session_id)))
            except ValueError:
                raise HTTPException(422, "Identifiant de partie invalide") from None
            session, _, _ = await session_access(db, identifier_uuid, actor)
            if not request.app.state.plugins.enabled(identifier, session.settings_json):
                raise HTTPException(409, "Plugin désactivé dans cette partie : " + identifier)
    return guard


def mount(app, registry):
    from dungeonbot_knowledge import Catalog
    bases = Catalog(roots=registry.knowledge_roots)
    if bases.bases:
        bases.default_id()  # Reject conflicting providers/defaults at startup.
    for identifier in registry.order:
        for reference in registry.plugins[identifier].routers:
            extension_router = resolve(reference)
            check_routes(app.routes, extension_router.routes)
            app.include_router(extension_router, dependencies=[Depends(guard_for(identifier))])


@router.get("/plugins")
async def available(request: Request, actor: Actor):
    return {"api_version": 1, "items": request.app.state.plugins.describe({})}


@router.get("/sessions/{session_id}/plugins")
async def session_plugins(session_id: UUID, request: Request, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor)
    return {"api_version": 1, "version": session.version,
            "items": request.app.state.plugins.describe(session.settings_json)}


@router.patch("/sessions/{session_id}/plugins")
async def activate(session_id: UUID, data: Activation, request: Request, db: DB, actor: Actor):
    await session_access(db, str(session_id), actor, manage=True)
    session = await lock_session(db, str(session_id))
    if session.version != data.expected_version:
        raise HTTPException(409, "Le lobby a changé ; actualisez les plugins")
    registry = request.app.state.plugins
    saved = {key: value for key, value in session.settings_json.get("plugins", {}).items() if key in registry.plugins}
    overrides = {**saved, **data.enabled}
    try:
        registry.validate(overrides)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    for identifier, enabled in data.enabled.items():
        if registry.plugins[identifier].knowledge_roots and session.status not in {"DRAFT", "READY"} and enabled != registry.enabled(identifier, session.settings_json):
            raise HTTPException(409, "Les modules de jeu sont figés après le démarrage")
    session.settings_json = {**session.settings_json, "plugins": overrides}
    session.version += 1
    # Only public activation flags enter the ledger, never plugin private data.
    await append_event(db, session.id, "plugins.changed", {"enabled": overrides, "version": session.version}, "plugins:" + secret())
    await db.commit()
    return {"version": session.version, "items": registry.describe(session.settings_json)}
