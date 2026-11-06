import asyncio
import base64
import json
import secrets
from datetime import timedelta
from time import time
from typing import Annotated, Literal
from uuid import UUID

import httpx
from argon2.exceptions import VerificationError
from cryptography.fernet import Fernet
from dungeonbot_contracts import Category, LedgerEvent, TimelineSnapshot, UtteranceProjection, WorkerEvent
from dungeonbot_contracts.telemetry import process_metrics
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.convertors import StringConvertor, register_url_convertor

from . import models as m
from . import schemas as s
from .builtin_plugins import catalog_for, registry_for
from .consent_checks import check_device_consents, consent_active, record_paper_consent
from .domain import (
    MANAGERS,
    act_as,
    append_event,
    campaign_access,
    client_tuning,
    device_access,
    event_json,
    ingest_worker,
    lock_session,
    roster_changed,
    seat_mode,
    session_access,
    session_tuning,
    table_seats,
    utterance_json,
    validate_attribution,
)
from .exports import ExportResponse, export_access, export_chunks
from .gpu import effective_health, worker_compatible
from .host_transport import personal_compute, privacy_control, session_control, session_health
from .privacy import erase_session, lock_person, remember_erasure, was_erased
from .security import (
    DUMMY_HASH,
    Principal,
    authenticate,
    aware,
    create_auth,
    digest,
    now,
    password_hasher,
    secret,
)
from .worker_link import release_parked


class SessionActionConvertor(StringConvertor):
    # Match only lifecycle commands so plugin paths can reach their own routers.
    regex = "ready|start|pause|resume|stop|restart"


register_url_convertor("session_action", SessionActionConvertor())

router = APIRouter(prefix="/api/v1")
internal = APIRouter(prefix="/internal")


async def database(request: Request):
    async with request.app.state.db.sessions() as db:
        yield db


DB = Annotated[AsyncSession, Depends(database)]


async def principal(request: Request, db: DB):
    return await authenticate(request, db)


Actor = Annotated[Principal, Depends(principal)]


def cipher(request):
    return Fernet(request.app.state.config.voice_encryption_key.encode())


def require_user(actor):
    if not actor.user:
        raise HTTPException(403, "Compte inscrit requis")


def person_json(person):
    return {"id": person.id, "display_name": person.display_name, "is_ephemeral": person.is_ephemeral}


def campaign_json(campaign, membership=None):
    return {
        "id": campaign.id,
        "name": campaign.name,
        "settings": campaign.settings_json,
        "role": membership.role if membership else "owner",
    }


def public_settings(settings):
    """Settings as shown to clients: the table tuning is reduced to the phone-side (capture) fields."""
    hidden = {"table_tuning", "seat_link", "admin_links", "table_seats", "person_sheets", "turns"}
    shown = {key: value for key, value in settings.items() if key not in hidden}
    shown["table_tuning_client"] = client_tuning(session_tuning(settings))
    # Table-link lobby (simple screen); seats themselves are served by /seats and /phone.
    shown["table_mode"] = bool(settings.get("seat_link") or settings.get("table_seats"))
    return shown


def session_json(session):
    return {
        "id": session.id,
        "campaign_id": session.campaign_id,
        "title": session.title,
        "status": session.status,
        "settings": public_settings(session.settings_json),
        "knowledge_base_id": session.knowledge_base_id,
        "knowledge_revision": session.knowledge_revision,
        "version": session.version,
        "last_seq": session.event_seq,
        "started_at": aware(session.started_at).isoformat() if session.started_at else None,
        "ended_at": aware(session.ended_at).isoformat() if session.ended_at else None,
    }


async def audit_person(db, person_id, kind, payload):
    sessions = (
        await db.scalars(
            select(m.SessionParticipant.session_id).where(
                m.SessionParticipant.person_id == person_id, m.SessionParticipant.left_at.is_(None)
            )
        )
    ).all()
    for session_id in sorted(sessions):
        await append_event(db, session_id, kind, {"person_id": person_id, **payload}, f"{kind}:{secret()}")


@router.post("/auth/register", status_code=201)
async def register(data: s.Register, request: Request, response: Response, db: DB):
    request.app.state.limiter.check(
        f"register:{(request.client.host if request.client else 'unknown')}", 5, 300
    )
    user = m.User(
        email=data.email.lower(), password_hash=await asyncio.to_thread(password_hasher.hash, data.password)
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "Adresse déjà utilisée") from None
    person = m.Person(user_id=user.id, display_name=data.display_name)
    db.add(person)
    await db.flush()
    await create_auth(db, response, request.app.state.config, person, user)
    await db.commit()
    return {"user_id": user.id, "person": person_json(person)}


@router.post("/auth/login")
async def login(data: s.Login, request: Request, response: Response, db: DB):
    request.app.state.limiter.check(
        f"login-ip:{(request.client.host if request.client else 'unknown')}", 20, 300
    )
    request.app.state.limiter.check(f"login-account:{digest(data.email.lower())}", 8, 300)
    user = await db.scalar(select(m.User).where(m.User.email == data.email.lower()))
    try:
        await asyncio.to_thread(
            password_hasher.verify, user.password_hash if user else DUMMY_HASH, data.password
        )
    except VerificationError:
        raise HTTPException(401, "Identifiants invalides") from None
    if not user or not user.is_active:
        raise HTTPException(401, "Identifiants invalides")
    person = await db.scalar(select(m.Person).where(m.Person.user_id == user.id))
    if not person:
        raise HTTPException(401, "Compte indisponible")
    await create_auth(db, response, request.app.state.config, person, user)
    await db.commit()
    return {"user_id": user.id, "person": person_json(person)}


@router.post("/auth/logout", status_code=204)
async def logout(response: Response, db: DB, actor: Actor):
    await db.delete(actor.auth)
    await db.commit()
    response.delete_cookie("db_session")
    response.delete_cookie("db_csrf")


@router.post("/auth/refresh")
async def refresh(request: Request, response: Response, db: DB, actor: Actor):
    await db.delete(actor.auth)
    await create_auth(db, response, request.app.state.config, actor.person, actor.user)
    await db.commit()
    return {"ok": True}


@router.get("/me")
async def me(actor: Actor):
    return {
        "user_id": actor.user_id,
        "email": actor.user.email if actor.user else None,
        "is_admin": actor.user.is_admin if actor.user else False,
        "person": person_json(actor.person),
    }


@router.patch("/me")
async def edit_me(data: s.ProfileEdit, db: DB, actor: Actor):
    actor.person.display_name = data.display_name
    await db.commit()
    return person_json(actor.person)


@router.get("/campaigns")
async def campaigns(db: DB, actor: Actor):
    require_user(actor)
    rows = (
        await db.execute(
            select(m.Campaign, m.CampaignMembership)
            .join(m.CampaignMembership)
            .where(m.CampaignMembership.user_id == actor.user_id)
            .order_by(m.Campaign.created_at.desc())
        )
    ).all()
    return [campaign_json(c, member) for c, member in rows]


@router.post("/campaigns", status_code=201)
async def create_campaign(data: s.CampaignCreate, db: DB, actor: Actor):
    require_user(actor)
    campaign = m.Campaign(
        owner_user_id=actor.user_id, name=data.name, settings_json=data.settings.model_dump()
    )
    db.add(campaign)
    await db.flush()
    db.add(m.CampaignMembership(campaign_id=campaign.id, user_id=actor.user_id, role="owner"))
    await db.commit()
    return campaign_json(campaign)


@router.get("/campaigns/{campaign_id}")
async def get_campaign(campaign_id: UUID, db: DB, actor: Actor):
    campaign, member = await campaign_access(db, str(campaign_id), actor)
    return campaign_json(campaign, member)


@router.patch("/campaigns/{campaign_id}")
async def edit_campaign(campaign_id: UUID, data: s.CampaignEdit, db: DB, actor: Actor):
    campaign, _ = await campaign_access(db, str(campaign_id), actor, True)
    if data.name is not None:
        campaign.name = data.name
    if data.settings is not None:
        # Keep the keys owned by other screens (lobby game context, last session summary).
        campaign.settings_json = {**(campaign.settings_json or {}), **data.settings.model_dump()}
    await db.commit()
    return campaign_json(campaign)


@router.delete("/campaigns/{campaign_id}", status_code=204)
async def delete_campaign(campaign_id: UUID, db: DB, actor: Actor):
    campaign, member = await campaign_access(db, str(campaign_id), actor)
    if member.role != "owner":
        raise HTTPException(403, "Propriétaire requis")
    sessions = list((await db.scalars(select(m.Session).where(m.Session.campaign_id == campaign.id))).all())
    if await db.scalar(
        select(m.Session.id).where(
            m.Session.campaign_id == campaign.id, m.Session.status.in_(["LIVE", "PAUSED", "STOPPING"])
        )
    ):
        raise HTTPException(409, "Arrêtez les sessions actives avant suppression")
    for session in sorted(sessions, key=lambda row: row.id):
        await erase_session(db, session.id)
    await db.delete(campaign)
    await db.commit()


class TransferOwnership(s.Input):
    new_owner_user_id: UUID


@router.post("/campaigns/{campaign_id}/transfer")
async def transfer_campaign(campaign_id: UUID, data: TransferOwnership, db: DB, actor: Actor):
    campaign, own = await campaign_access(db, str(campaign_id), actor)
    if own.role != "owner":
        raise HTTPException(403, "Propriétaire requis")
    target_user = await db.scalar(select(m.User).where(m.User.id == str(data.new_owner_user_id)).with_for_update())
    if not target_user or not target_user.is_active:
        raise HTTPException(422, "Choisissez un membre inscrit actif")
    target = await db.scalar(select(m.CampaignMembership).join(m.User).where(
        m.CampaignMembership.campaign_id == campaign.id,
        m.CampaignMembership.user_id == str(data.new_owner_user_id), m.User.is_active.is_(True),
    ).with_for_update(of=m.CampaignMembership))
    if not target or target.user_id == actor.user_id:
        raise HTTPException(422, "Choisissez un autre membre inscrit actif")
    from sqlalchemy import update

    changed = await db.scalar(update(m.Campaign).where(
        m.Campaign.id == campaign.id, m.Campaign.owner_user_id == actor.user_id
    ).values(owner_user_id=target.user_id).returning(m.Campaign.id))
    if not changed:
        raise HTTPException(409, "Propriété modifiée simultanément")
    own.role, target.role = "co_gm", "owner"
    await db.commit()
    return {"id": campaign.id, "owner_user_id": target.user_id}


@router.get("/campaigns/{campaign_id}/members")
async def members(campaign_id: UUID, db: DB, actor: Actor):
    await campaign_access(db, str(campaign_id), actor, True)
    rows = (
        await db.execute(
            select(m.CampaignMembership, m.User)
            .join(m.User)
            .where(m.CampaignMembership.campaign_id == str(campaign_id))
        )
    ).all()
    return [
        {
            "id": member.id,
            "user_id": user.id,
            "email": user.email,
            "role": member.role,
            "permissions": member.permissions_json,
        }
        for member, user in rows
    ]


@router.put("/campaigns/{campaign_id}/members")
async def set_member(campaign_id: UUID, data: s.MemberEdit, db: DB, actor: Actor):
    _, own = await campaign_access(db, str(campaign_id), actor, True)
    if own.role != "owner":
        raise HTTPException(403, "Propriétaire requis pour attribuer les droits")
    user = await db.scalar(
        select(m.User).where(m.User.email == data.email.lower(), m.User.is_active.is_(True))
    )
    if not user:
        raise HTTPException(404, "Compte introuvable")
    member = await db.scalar(
        select(m.CampaignMembership).where(
            m.CampaignMembership.campaign_id == str(campaign_id), m.CampaignMembership.user_id == user.id
        )
    )
    if member and member.role == "owner":
        raise HTTPException(409, "Le rôle propriétaire ne peut pas être remplacé")
    if not member:
        member = m.CampaignMembership(campaign_id=str(campaign_id), user_id=user.id)
        db.add(member)
    member.role, member.permissions_json = data.role, {"can_export": data.can_export}
    await db.commit()
    return {"id": member.id, "role": member.role}


@router.delete("/campaigns/{campaign_id}/members/{member_id}", status_code=204)
async def remove_member(campaign_id: UUID, member_id: UUID, db: DB, actor: Actor):
    _, own = await campaign_access(db, str(campaign_id), actor, True)
    member = await db.get(m.CampaignMembership, str(member_id))
    if own.role != "owner" or not member or member.campaign_id != str(campaign_id) or member.role == "owner":
        raise HTTPException(403, "Suppression interdite")
    person_ids = list((await db.scalars(select(m.Person.id).where(m.Person.user_id == member.user_id))).all())
    session_ids = list(
        (await db.scalars(select(m.Session.id).where(m.Session.campaign_id == str(campaign_id)))).all()
    )
    participants = (
        await db.scalars(
            select(m.SessionParticipant).where(
                m.SessionParticipant.person_id.in_(person_ids),
                m.SessionParticipant.session_id.in_(session_ids),
            )
        )
    ).all()
    for participant in participants:
        participant.left_at = now()
        participant.role = "player"
    await db.delete(member)
    await db.commit()


@router.get("/campaigns/{campaign_id}/characters")
async def characters(campaign_id: UUID, db: DB, actor: Actor):
    await campaign_access(db, str(campaign_id), actor)
    chars = (await db.scalars(select(m.Character).where(m.Character.campaign_id == str(campaign_id)))).all()
    return [{"id": c.id, "name": c.name, "kind": c.kind, "owner_person_id": c.owner_person_id} for c in chars]


@router.post("/campaigns/{campaign_id}/characters", status_code=201)
async def create_character(campaign_id: UUID, data: s.CharacterCreate, db: DB, actor: Actor):
    _, membership = await campaign_access(db, str(campaign_id), actor)
    owner = str(data.owner_person_id) if data.owner_person_id else actor.person.id
    if (owner != actor.person.id or data.kind == "NPC") and membership.role not in MANAGERS:
        raise HTTPException(403, "Droit MJ requis")
    if not await db.get(m.Person, owner):
        raise HTTPException(422, "Personne inconnue")
    character = m.Character(
        campaign_id=str(campaign_id), name=data.name, kind=data.kind, owner_person_id=owner
    )
    db.add(character)
    await db.commit()
    return {"id": character.id, "name": character.name, "kind": character.kind, "owner_person_id": owner}


@router.get("/campaigns/{campaign_id}/sessions")
async def sessions(campaign_id: UUID, db: DB, actor: Actor):
    await campaign_access(db, str(campaign_id), actor)
    rows = (
        await db.scalars(
            select(m.Session)
            .where(m.Session.campaign_id == str(campaign_id))
            .order_by(m.Session.created_at.desc())
        )
    ).all()
    return [session_json(row) for row in rows]


@router.post("/campaigns/{campaign_id}/sessions", status_code=201)
async def create_session(campaign_id: UUID, data: s.SessionCreate, db: DB, actor: Actor):
    await campaign_access(db, str(campaign_id), actor, True)
    try:
        store = catalog_for(db)
        selected = data.knowledge_base_id or (store.default_id() if store.bases else None)
        base = store.get(selected) if selected else None
    except ValueError:
        raise HTTPException(422, "Base de jeu inconnue") from None
    session = m.Session(
        campaign_id=str(campaign_id), title=data.title, settings_json=data.settings.model_dump(),
        knowledge_base_id=base["id"] if base else None, knowledge_revision=base["revision"] if base else None,
    )
    db.add(session)
    await db.flush()
    db.add(m.SessionParticipant(session_id=session.id, person_id=actor.person.id, role="co_gm", is_player=False))
    await append_event(db, session.id, "session.created", session_json(session), f"create:{session.id}")
    await db.commit()
    return session_json(session)


@router.get("/sessions/{session_id}")
async def get_session(session_id: UUID, db: DB, actor: Actor):
    session, own, manager = await session_access(db, str(session_id), actor)
    participants = (
        await db.execute(
            select(m.SessionParticipant, m.Person)
            .join(m.Person)
            .where(m.SessionParticipant.session_id == session.id, m.SessionParticipant.left_at.is_(None))
        )
    ).all()
    devices = (
        await db.scalars(select(m.CaptureDevice).where(m.CaptureDevice.session_id == session.id))
    ).all()
    people = []
    campaign_gms = set((await db.scalars(select(m.CampaignMembership.user_id).where(
        m.CampaignMembership.campaign_id == session.campaign_id, m.CampaignMembership.role.in_(MANAGERS)))).all())
    for participant, person in participants:
        profile = await db.scalar(
            select(m.VoiceProfile.id).where(
                m.VoiceProfile.person_id == person.id,
                m.VoiceProfile.revoked_at.is_(None),
                (m.VoiceProfile.expires_at.is_(None) | (m.VoiceProfile.expires_at > now())),
            )
        )
        character = await db.get(m.Character, participant.character_id) if participant.character_id else None
        gm_from_campaign = person.user_id in campaign_gms
        roles = (["gm"] if gm_from_campaign or participant.role in MANAGERS else [])
        if participant.is_compute_provider:
            roles.append("compute_provider")
        if participant.is_player:
            roles.append("player")
        people.append(
            {
                "participant_id": participant.id,
                "person": person_json(person),
                "role": participant.role,
                "roles": roles,
                "gm_from_campaign": gm_from_campaign,
                "is_player": participant.is_player,
                "is_compute_provider": participant.is_compute_provider,
                "character_id": participant.character_id,
                "character_name": character.name if character else None,
                "voice_enrolled": bool(profile),
                "capture_consent": bool(await consent_active(db, person.id, "capture")),
            }
        )
    device_rows = []
    for device in devices:
        ids = list(
            (
                await db.scalars(
                    select(m.CaptureDevicePerson.participant_id).where(
                        m.CaptureDevicePerson.device_id == device.id
                    )
                )
            ).all()
        )
        device_rows.append(
            {
                "id": device.id,
                "name": device.name,
                "owner_participant_id": device.owner_participant_id,
                "status": device.status,
                "quality": device.quality_json,
                "participant_ids": ids,
            }
        )
    chars = (
        await db.scalars(select(m.Character).where(m.Character.campaign_id == session.campaign_id))
    ).all()
    return {
        **session_json(session),
        "participants": people,
        "devices": device_rows,
        "characters": [{"id": c.id, "name": c.name} for c in chars],
        "can_manage": manager,
        "can_supply_compute": bool(actor.user_id and (manager or (own and own.is_compute_provider))),
        "own_participant_id": own.id if own else None,
    }


@router.patch("/sessions/{session_id}")
async def edit_session(session_id: UUID, data: s.SessionEdit, db: DB, actor: Actor):
    await session_access(db, str(session_id), actor, True)
    session = await lock_session(db, str(session_id))
    if session.status not in {"DRAFT", "READY"}:
        raise HTTPException(409, "Paramètres figés pendant la capture")
    if data.title is not None:
        session.title = data.title
    if data.settings is not None:
        session.settings_json = {**session.settings_json, **data.settings.model_dump()}
    if data.knowledge_base_id is not None:
        try:
            base = catalog_for(db).get(data.knowledge_base_id)
        except ValueError:
            raise HTTPException(422, "Base de jeu inconnue") from None
        session.knowledge_base_id, session.knowledge_revision = base["id"], base["revision"]
    session.version += 1
    await append_event(db, session.id, "session.updated", session_json(session), f"update:{secret()}")
    await db.commit()
    return session_json(session)


@router.delete("/sessions/{session_id}", status_code=204)
async def delete_session(session_id: UUID, request: Request, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, True)
    if session.status in {"LIVE", "PAUSED", "STOPPING"}:
        raise HTTPException(409, "Arrêtez la capture avant suppression")
    await erase_session(db, session.id)
    await db.commit()
    request.app.state.table_calibration.pop(session.id, None)
    request.app.state.live_since.pop(session.id, None)
    request.app.state.audio_progress.pop(session.id, None)


@router.post("/sessions/{session_id}/participants", status_code=201)
async def join_session(session_id: UUID, db: DB, actor: Actor):
    session = await db.get(m.Session, str(session_id))
    if not session:
        raise HTTPException(404, "Session introuvable")
    await campaign_access(db, session.campaign_id, actor)
    participant = await db.scalar(
        select(m.SessionParticipant).where(
            m.SessionParticipant.session_id == session.id, m.SessionParticipant.person_id == actor.person.id
        )
    )
    if not participant:
        participant = m.SessionParticipant(session_id=session.id, person_id=actor.person.id, role="player")
        db.add(participant)
    else:
        participant.left_at = None
    await db.commit()
    return {"participant_id": participant.id}


@router.patch("/sessions/{session_id}/participants/{participant_id}")
async def edit_participant(
    session_id: UUID, participant_id: UUID, data: s.ParticipantEdit, request: Request, db: DB, actor: Actor
):
    session, own, manager = await session_access(db, str(session_id), actor)
    session = await lock_session(db, session.id)
    _, own, manager = await session_access(db, session.id, actor)
    participant = await db.get(m.SessionParticipant, str(participant_id))
    if not participant or participant.session_id != session.id:
        raise HTTPException(404, "Participant introuvable")
    if (not own or own.id != participant.id) and not manager:
        raise HTTPException(403, "Modification interdite")
    if data.role is not None:
        if not manager:
            raise HTTPException(403, "Droit MJ requis")
        participant.role = data.role
    if data.is_compute_provider is not None:
        if not manager:
            raise HTTPException(403, "Seul le MJ délègue le calcul")
        person = await db.get(m.Person, participant.person_id)
        if data.is_compute_provider and (not person or not person.user_id):
            raise HTTPException(422, "Un fournisseur nommé doit avoir un compte ; sinon déléguez un lien d’appairage")
        participant.is_compute_provider = data.is_compute_provider
    if data.is_player is not None:
        participant.is_player = data.is_player
    if "character_id" in data.model_fields_set:
        await validate_attribution(
            db, session, participant.person_id, str(data.character_id) if data.character_id else None
        )
        participant.character_id = str(data.character_id) if data.character_id else None
    disconnect = False
    if data.role is not None or data.is_compute_provider is not None:
        await db.flush()
        lease = await db.scalar(select(m.LocalHost).where(m.LocalHost.session_id == session.id))
        auth = await db.get(m.AuthSession, lease.auth_session_id) if lease else None
        if lease and auth and auth.person_id == participant.person_id:
            from .local_hosts import lease_access

            try:
                await lease_access(db, lease)
            except HTTPException:
                lease.revoked_at, lease.pairing_hash, lease.credential_hash = now(), None, None
                disconnect = True
    await append_event(
        db, session.id, "participant.updated", {"participant_id": participant.id}, f"participant:{secret()}"
    )
    await db.commit()
    if disconnect:
        await request.app.state.hosts.disconnect(session.id)
    return {"participant_id": participant.id}


@router.post("/sessions/{session_id}/invite", status_code=201)
async def invite(session_id: UUID, data: s.InviteCreate, request: Request, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, True)
    # A compact bearer invitation still carries 120 bits of random entropy.
    token = secrets.token_urlsafe(15)
    invitation = m.Invitation(
        session_id=session.id,
        token_hash=digest(token),
        expires_at=now() + timedelta(hours=data.expires_hours),
        max_uses=data.max_uses,
    )
    db.add(invitation)
    await db.commit()
    # URL fragment avoids sending invitation tokens in HTTP/access logs or Referer.
    return {
        "id": invitation.id,
        "url": f"{request.app.state.config.public_origin}/j#{token}",
        "token": token,
        "expires_at": invitation.expires_at.isoformat(),
        "max_uses": invitation.max_uses,
    }


@router.get("/sessions/{session_id}/invitations")
async def invitations(session_id: UUID, db: DB, actor: Actor):
    await session_access(db, str(session_id), actor, True)
    rows = (await db.scalars(select(m.Invitation).where(m.Invitation.session_id == str(session_id)))).all()
    return [
        {
            "id": row.id,
            "expires_at": row.expires_at.isoformat(),
            "uses": row.uses,
            "max_uses": row.max_uses,
            "revoked": bool(row.revoked_at),
        }
        for row in rows
    ]


@router.delete("/sessions/{session_id}/invitations/{invitation_id}", status_code=204)
async def revoke_invite(session_id: UUID, invitation_id: UUID, db: DB, actor: Actor):
    await session_access(db, str(session_id), actor, True)
    invitation = await db.get(m.Invitation, str(invitation_id))
    if not invitation or invitation.session_id != str(session_id):
        raise HTTPException(404, "Invitation introuvable")
    invitation.revoked_at = now()
    await db.commit()


class Redeem(s.Join):
    token: str = Query(min_length=20, max_length=100)


@router.post("/invitations/redeem")
async def redeem(data: Redeem, request: Request, response: Response, db: DB):
    request.app.state.limiter.check(
        f"redeem:{(request.client.host if request.client else 'unknown')}", 30, 300
    )
    invitation = await db.scalar(select(m.Invitation).where(m.Invitation.token_hash == digest(data.token)))
    if not invitation:
        raise HTTPException(404, "Invitation invalide")
    session = await lock_session(db, invitation.session_id)
    await db.refresh(invitation)
    if (
        invitation.revoked_at
        or aware(invitation.expires_at) <= now()
        or invitation.uses >= invitation.max_uses
    ):
        raise HTTPException(410, "Invitation expirée, utilisée ou révoquée")
    if table_seats(session.settings_json) or invitation.id == (session.settings_json.get("seat_link") or {}).get(
            "invitation_id"):
        # Prepared table: only the listed players, through the table link (no unknown people).
        raise HTTPException(409, "Cette table est préparée : scannez le QR code de la table et choisissez votre place")
    current = await authenticate(request, db, optional=True)
    # Existing registered users keep their identity and auth session. Guests get a session-scoped identity.
    person = (
        current.person
        if current and current.user
        else m.Person(display_name=data.display_name, is_ephemeral=True, owner_session_id=session.id)
    )
    if not current or not current.user:
        db.add(person)
        await db.flush()
        await create_auth(db, response, request.app.state.config, person)
    participant = await db.scalar(
        select(m.SessionParticipant).where(
            m.SessionParticipant.session_id == session.id, m.SessionParticipant.person_id == person.id
        )
    )
    if not participant:
        participant = m.SessionParticipant(
            session_id=session.id, person_id=person.id, role="guest" if person.is_ephemeral else "player"
        )
        db.add(participant)
    else:
        participant.left_at = None
    if data.character_name:
        character = m.Character(
            campaign_id=session.campaign_id, name=data.character_name, owner_person_id=person.id
        )
        db.add(character)
        await db.flush()
        participant.character_id = character.id
    invitation.uses += 1
    await db.flush()
    await append_event(
        db,
        session.id,
        "participant.joined",
        {"participant_id": participant.id, "person_id": person.id},
        f"join:{invitation.id}:{invitation.uses}",
    )
    await db.commit()
    return {"session_id": session.id, "participant_id": participant.id, "person": person_json(person)}


@router.post("/sessions/{session_id}/participants/guest", status_code=201)
async def guest_handoff(session_id: UUID, request: Request, db: DB, actor: Actor):
    # Any participant can hand a separate consent-capable invitation to a person near their phone.
    session, participant, _ = await session_access(db, str(session_id), actor)
    if not participant:
        raise HTTPException(409, "Rejoignez d'abord ce lobby")
    if table_seats(session.settings_json):
        raise HTTPException(409, "Table préparée : ajoutez le joueur avec « Ajouter un joueur sur ce téléphone »")
    token = secret()
    invitation = m.Invitation(
        session_id=session.id, token_hash=digest(token), expires_at=now() + timedelta(hours=1), max_uses=1
    )
    db.add(invitation)
    await db.commit()
    return {
        "id": invitation.id,
        "url": f"{request.app.state.config.public_origin}/join#{token}",
        "token": token,
        "notice": "Chaque adulte ouvre ce lien et donne personnellement son consentement.",
    }


@router.post("/sessions/{session_id}/devices", status_code=201)
async def register_device(session_id: UUID, data: s.DeviceCreate, request: Request, db: DB, actor: Actor):
    request.app.state.limiter.check(f"devices:{actor.person.id}", 30, 3600)
    session, own, _ = await session_access(db, str(session_id), actor)
    if not own:
        raise HTTPException(409, "Rejoignez d'abord la session")
    ids = set(map(str, data.participant_ids))
    if own.id not in ids:
        raise HTTPException(422, "Incluez le propriétaire dans le groupe")
    rows = (
        await db.scalars(
            select(m.SessionParticipant).where(
                m.SessionParticipant.id.in_(ids),
                m.SessionParticipant.session_id == session.id,
                m.SessionParticipant.left_at.is_(None),
            )
        )
    ).all()
    if len(rows) != len(ids):
        raise HTTPException(422, "Participant hors session")
    await lock_session(db, session.id)
    if seat_mode(session.settings_json):
        for row in rows:  # the owner opening a microphone needs no seat first
            await record_paper_consent(db, row.person_id)
    if data.device_id:
        device = await device_access(db, session.id, str(data.device_id), actor)
        if device.id in request.app.state.audio_devices:
            raise HTTPException(
                409, "Ce microphone est encore connecté. Arrêtez-le avant de changer son groupe."
            )
        await db.execute(delete(m.CaptureDevicePerson).where(m.CaptureDevicePerson.device_id == device.id))
        device.name, device.status = data.name, "REGISTERED"
        release_parked(request.app.state, device_id=device.id)
    else:
        device = m.CaptureDevice(session_id=session.id, owner_participant_id=own.id, name=data.name)
        db.add(device)
        await db.flush()
    for participant_id in ids:
        db.add(m.CaptureDevicePerson(device_id=device.id, participant_id=participant_id))
    await append_event(db, session.id, "device.registered", {"device_id": device.id}, f"device:{secret()}")
    await db.commit()
    return {"id": device.id, "status": device.status}


@router.patch("/sessions/{session_id}/devices/{device_id}")
async def set_device_status(
    session_id: UUID, device_id: UUID, data: s.DeviceStatus, request: Request, db: DB, actor: Actor
):
    await lock_session(db, str(session_id))
    device = await device_access(db, str(session_id), str(device_id), actor)
    if data.status in {"READY", "MUTED"}:
        await check_device_consents(db, device)
        active = (
            await db.scalars(
                select(m.CaptureDevice.id).where(
                    m.CaptureDevice.session_id == str(session_id),
                    m.CaptureDevice.id != device.id,
                    m.CaptureDevice.status.in_(["READY", "CONNECTED", "MUTED"]),
                )
            )
        ).all()
        if len(active) >= request.app.state.config.max_devices_per_session:
            raise HTTPException(409, "Nombre maximal de microphones actifs atteint")
    device.status = data.status
    if data.status in {"REGISTERED", "SUSPENDED"}:
        # Deliberately stopped: the silence that follows is not a socket_down hole.
        request.app.state.audio_progress.get(str(session_id), {}).pop(device.id, None)
        release_parked(request.app.state, device_id=device.id)
    await append_event(
        db,
        str(session_id),
        "device.quality",
        {"device_id": device.id, "status": device.status},
        f"quality:{secret()}",
    )
    await roster_changed(db, str(session_id))
    await db.commit()
    return {"id": device.id, "status": device.status}


@router.post("/sessions/{session_id}/tickets")
async def ticket(session_id: UUID, data: s.TicketCreate, request: Request, db: DB, actor: Actor):
    await session_access(db, str(session_id), actor)
    if data.purpose == "audio":
        await lock_session(db, str(session_id))
        if data.device_id is None:
            raise HTTPException(422, "Appareil requis")
        device = await device_access(db, str(session_id), str(data.device_id), actor)
        await check_device_consents(db, device)
        if device.status not in {"READY", "CONNECTED", "MUTED", "DISCONNECTED"}:
            raise HTTPException(409, "Préparez le microphone avant connexion")
        if device.status == "DISCONNECTED":
            active = await db.scalar(
                select(func.count()).select_from(m.CaptureDevice).where(
                    m.CaptureDevice.session_id == str(session_id),
                    m.CaptureDevice.id != device.id,
                    m.CaptureDevice.status.in_(["READY", "CONNECTED", "MUTED"]),
                )
            )
            if active >= request.app.state.config.max_devices_per_session:
                raise HTTPException(409, "Nombre maximal de microphones actifs atteint")
            device.status = "READY"
    token = secret()
    db.add(
        m.WSTicket(
            token_hash=digest(token),
            auth_session_id=actor.auth.id,
            session_id=str(session_id),
            purpose=data.purpose,
            device_id=str(data.device_id) if data.purpose == "audio" else None,
            expires_at=now() + timedelta(seconds=request.app.state.config.ticket_ttl_seconds),
        )
    )
    await db.commit()
    return {"ticket": token, "expires_in": request.app.state.config.ticket_ttl_seconds}


@router.post("/sessions/{session_id}/{action:session_action}")
async def transition(
    session_id: UUID,
    action: Literal["ready", "start", "pause", "resume", "stop", "restart"],
    request: Request,
    db: DB,
    actor: Actor,
):
    await session_access(db, str(session_id), actor, True)
    session = await lock_session(db, str(session_id))
    allowed = {
        "ready": ({"DRAFT"}, "READY", "session.ready"),
        "start": ({"READY"}, "LIVE", "session.started"),
        "pause": ({"LIVE"}, "PAUSED", "session.paused"),
        "resume": ({"PAUSED"}, "LIVE", "session.resumed"),
        "stop": ({"LIVE", "PAUSED"}, "STOPPING", "session.stopping"),
        # A lobby is a campaign: nothing is final, and STOPPING comes back too if its flush never ended.
        "restart": ({"ENDED", "STOPPING"}, "READY", "session.reopened"),
    }
    before, after, kind = allowed[action]
    if session.status not in before:
        raise HTTPException(409, f"Transition {session.status} → {after} interdite")
    if action in {"start", "resume"}:
        devices = (
            await db.scalars(
                select(m.CaptureDevice).where(
                    m.CaptureDevice.session_id == session.id,
                    m.CaptureDevice.status.in_(["READY", "CONNECTED", "MUTED"]),
                )
            )
        ).all()
        if not devices and (action == "resume" or session.started_at):
            # A network loss while paused, or the stop before a restart, may release the last microphone.
            # Restore one previously prepared, still-consented device under the
            # session lock; the regular ticket admission handles other devices.
            disconnected = (
                await db.scalars(
                    select(m.CaptureDevice).where(
                        m.CaptureDevice.session_id == session.id,
                        m.CaptureDevice.status == "DISCONNECTED",
                    ).order_by(m.CaptureDevice.updated_at.desc())
                )
            ).all()
            for device in disconnected:
                try:
                    await check_device_consents(db, device)
                except HTTPException:
                    continue
                device.status = "READY"
                devices = [device]
                break
        if not devices:
            raise HTTPException(409, "Préparez au moins un microphone")
        for device in devices:
            await check_device_consents(db, device)
        health = await session_health(request.app, session)
        if not health.get("ready"):
            raise HTTPException(503, "Service GPU indisponible : aucune capture démarrée")
        if not worker_compatible(request.app.state.config, health.get("mode")):
            raise HTTPException(503, "Un worker de production est requis")
    session.status = after
    session.version += 1
    if action == "start":
        # Kept across restarts: it is the origin of the timeline, so new audio lands after the old audio.
        session.started_at = session.started_at or now()
    if action == "restart":
        session.ended_at = None
    await append_event(
        db, session.id, kind, session_json(session), f"transition:{session.id}:{session.version}"
    )
    await db.commit()
    request.app.state.session_states[session.id] = session.status
    if action in {"start", "resume"}:
        request.app.state.live_since[session.id] = time() * 1000
    if action == "stop":
        request.app.state.table_calibration.pop(session.id, None)
        request.app.state.live_since.pop(session.id, None)
        request.app.state.audio_progress.pop(session.id, None)
        release_parked(request.app.state, session_id=session.id)
    # Flush requires worker callbacks to acquire session lock; never hold DB transaction during RPC.
    if action == "stop":
        try:
            await asyncio.wait_for(
                session_control(request.app, session, {"session_id": session.id, "action": "stop"}),
                request.app.state.config.worker_flush_timeout_seconds + 5,
            )
        except (TimeoutError, httpx.HTTPError):
            await append_event(
                db,
                session.id,
                "audio.gap",
                {"reason": "stop_flush_timeout", "needs_review": True},
                f"stop-gap:{session.id}:{session.version}",
            )
        session = await lock_session(db, session.id)
        if session.status == "STOPPING":
            session.status, session.ended_at = "ENDED", now()
            session.version += 1
            await append_event(db, session.id, "session.ended", session_json(session),
                               f"ended:{session.id}:{session.version}")
            await db.commit()
            request.app.state.session_states[session.id] = session.status
    return session_json(session)


@router.get("/consents/me")
async def consents(db: DB, actor: Actor):
    rows = (await db.scalars(select(m.Consent).where(m.Consent.person_id == actor.person.id))).all()
    return [
        {
            "id": row.id,
            "scope": row.scope,
            "granted": row.withdrawn_at is None,
            "version": row.version,
            "granted_at": row.granted_at.isoformat(),
        }
        for row in rows
    ]


CONSENT_TEXT = {
    "capture": "J'accepte la capture et la transcription de ma voix pour les parties auxquelles je participe.",
    "voiceprint": "J'accepte la création d'une empreinte biométrique pour identifier ma voix. Je peux jouer sans empreinte et la supprimer.",
    "reference_audio": "J'accepte la conservation chiffrée de mes extraits d'enrôlement pendant la durée affichée.",
    "session_audio": "J'accepte la conservation chiffrée de l'audio de cette partie selon sa durée de rétention.",
    "remote_llm": "J'accepte l'envoi du texte de mes répliques au prestataire externe annoncé dans le lobby.",
}


@router.get("/consents/policy")
async def policy():
    return {"version": 1, "scopes": CONSENT_TEXT}


@router.post("/consents")
async def consent(data: s.ConsentInput, request: Request, db: DB, actor: Actor):
    await lock_person(db, actor.person.id)
    sessions = (await db.scalars(select(m.SessionParticipant.session_id).where(
        m.SessionParticipant.person_id == actor.person.id,
    ))).all()
    for session_id in sorted(set(sessions)):
        await lock_session(db, session_id)
    active = await consent_active(db, actor.person.id, data.scope)
    if data.granted:
        if not active:
            active = m.Consent(
                person_id=actor.person.id,
                scope=data.scope,
                legal_text_hash=digest(CONSENT_TEXT[data.scope]),
                version=1,
            )
            db.add(active)
        await audit_person(db, actor.person.id, "consent.granted", {"scope": data.scope})
        if data.scope == "capture" and await db.scalar(select(m.VoiceProfile.id).where(m.VoiceProfile.person_id == actor.person.id)):
            db.add(m.WorkerCommand(payload_json={"action": "refresh_person", "person_id": actor.person.id}))
    else:
        all_active = (
            await db.scalars(
                select(m.Consent).where(
                    m.Consent.person_id == actor.person.id,
                    m.Consent.scope == data.scope,
                    m.Consent.withdrawn_at.is_(None),
                )
            )
        ).all()
        for row in all_active:
            row.withdrawn_at = now()
        await remember_erasure(db, "consent", [row.id for row in all_active])
        if data.scope == "capture":
            db.add(m.WorkerCommand(payload_json={"action": "revoke_person", "person_id": actor.person.id}))
        if data.scope == "voiceprint":
            db.add(m.WorkerCommand(payload_json={"action": "revoke_person", "person_id": actor.person.id}))
            await db.execute(
                delete(m.EnrollmentAttempt).where(m.EnrollmentAttempt.person_id == actor.person.id)
            )
            await db.execute(delete(m.VoiceProfile).where(m.VoiceProfile.person_id == actor.person.id))
        if data.scope == "reference_audio":
            ids = select(m.VoiceProfile.id).where(m.VoiceProfile.person_id == actor.person.id)
            await db.execute(delete(m.VoiceSample).where(m.VoiceSample.profile_id.in_(ids)))
        if data.scope in {"capture", "session_audio", "remote_llm"}:
            devices = (
                await db.scalars(
                    select(m.CaptureDevice)
                    .join(m.CaptureDevicePerson, m.CaptureDevicePerson.device_id == m.CaptureDevice.id)
                    .join(
                        m.SessionParticipant, m.SessionParticipant.id == m.CaptureDevicePerson.participant_id
                    )
                    .where(m.SessionParticipant.person_id == actor.person.id)
                )
            ).all()
            for device in devices:
                device.status = "SUSPENDED"
                if data.scope in {"capture", "session_audio"}:
                    await db.execute(delete(m.RetainedAudio).where(m.RetainedAudio.device_id == device.id))
        await audit_person(db, actor.person.id, "consent.withdrawn", {"scope": data.scope})
    await db.commit()
    if not data.granted and data.scope in {"voiceprint", "capture"}:
        try:
            await privacy_control(request.app, {"action": "revoke_person", "person_id": actor.person.id})
        except httpx.HTTPError:
            pass
    return {"scope": data.scope, "granted": data.granted}


@router.post("/voice-profiles/enroll/start", status_code=201)
async def enroll_start(data: s.EnrollStart, request: Request, db: DB, actor: Actor,
                       session_id: UUID | None = None, as_person: UUID | None = None):
    actor = await act_as(db, actor, session_id, as_person)
    request.app.state.limiter.check(f"enroll:{actor.person.id}", 10, 3600)
    await lock_person(db, actor.person.id)
    active = await consent_active(db, actor.person.id, "voiceprint")
    if not active:
        raise HTTPException(409, "Consentement biométrique individuel requis")
    if data.keep_reference_audio and not await consent_active(db, actor.person.id, "reference_audio"):
        raise HTTPException(409, "Consentement extraits audio requis")
    attempt = m.EnrollmentAttempt(
        person_id=actor.person.id,
        consent_id=active.id,
        keep_reference_audio=data.keep_reference_audio,
        takes_ciphertext=cipher(request).encrypt(b"[]"),
        expires_at=now() + timedelta(minutes=30),
    )
    db.add(attempt)
    await db.commit()
    return {"attempt_id": attempt.id, "minimum_speech_seconds": 20, "recommended_takes": 3, "max_seconds": 60}


async def get_attempt(db, attempt_id, actor):
    attempt = await db.get(m.EnrollmentAttempt, str(attempt_id), populate_existing=True)
    if not attempt or attempt.person_id != actor.person.id:
        raise HTTPException(404, "Enrôlement introuvable")
    consent = await db.get(m.Consent, attempt.consent_id, populate_existing=True)
    if aware(attempt.expires_at) <= now() or not consent or consent.withdrawn_at:
        raise HTTPException(410, "Enrôlement expiré ou consentement retiré")
    return attempt


@router.post("/voice-profiles/enroll/{attempt_id}/takes")
async def enrollment_take(attempt_id: UUID, request: Request, db: DB, actor: Actor,
                          session_id: UUID | None = None, as_person: UUID | None = None):
    actor = await act_as(db, actor, session_id, as_person)
    await lock_person(db, actor.person.id)
    attempt = await get_attempt(db, attempt_id, actor)
    pcm = await request.body()
    if not 16000 * 2 <= len(pcm) <= 20 * 16000 * 2 or len(pcm) % 2:
        raise HTTPException(422, "Prise attendue : PCM16 mono 16 kHz, entre 1 et 20 secondes")
    takes = json.loads(cipher(request).decrypt(attempt.takes_ciphertext))
    if len(takes) >= 6 or sum(len(base64.b64decode(t)) for t in takes) + len(pcm) > 60 * 32000:
        raise HTTPException(422, "Enrôlement limité à six prises et 60 secondes")
    takes.append(base64.b64encode(pcm).decode())
    attempt.takes_ciphertext = cipher(request).encrypt(json.dumps(takes).encode())
    await db.commit()
    return {
        "takes": len(takes),
        "captured_seconds": sum(len(base64.b64decode(t)) for t in takes) / 32000,
        "quality_status": "pending_gpu_validation",
    }


class EnrollComplete(s.Input):
    attempt_id: UUID


@router.post("/voice-profiles/enroll/complete", status_code=201)
async def enroll_complete(data: EnrollComplete, request: Request, db: DB, actor: Actor, session_id: UUID | None = None,
                          as_person: UUID | None = None):
    actor = await act_as(db, actor, session_id, as_person)
    attempt = await get_attempt(db, data.attempt_id, actor)
    takes = [base64.b64decode(t) for t in json.loads(cipher(request).decrypt(attempt.takes_ciphertext))]
    if not takes:
        raise HTTPException(422, "Enregistrez au moins une prise")
    # Inference must not hold database locks. Revalidate the attempt/consent
    # after the RPC under the same person lock used by withdrawal and deletion.
    await db.commit()
    try:
        peer = await personal_compute(request.app, db, actor, session_id)
        result = (await peer.rpc("enroll", {"pcm": base64.b64encode(b"".join(takes)).decode()})) if peer else (
            await request.app.state.gpu.enroll(b"".join(takes), actor.person.id))
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 422:
            raise HTTPException(
                422, "Qualité insuffisante : au moins 20 secondes de parole claire sans mélange"
            ) from None
        raise HTTPException(503, "Validation GPU indisponible") from None
    except httpx.HTTPError:
        raise HTTPException(503, "Validation GPU indisponible") from None
    if not worker_compatible(request.app.state.config, result.get("mode")):
        raise HTTPException(503, "Enrôlement par un worker de production requis")
    if not result.get("accepted") or result.get("speech_seconds", 0) < 20 or not result.get("embeddings"):
        raise HTTPException(422, "Parole claire insuffisante ; recommencez")
    await lock_person(db, actor.person.id)
    attempt = await get_attempt(db, data.attempt_id, actor)
    prior_profiles = list((await db.scalars(select(m.VoiceProfile.id).where(m.VoiceProfile.person_id == actor.person.id))).all())
    await remember_erasure(db, "profile", prior_profiles)
    await db.execute(delete(m.VoiceProfile).where(m.VoiceProfile.person_id == actor.person.id))
    profile = m.VoiceProfile(
        person_id=actor.person.id,
        consent_id=attempt.consent_id,
        model_id=result["model_id"],
        embedding_ciphertext=cipher(request).encrypt(json.dumps(result["embeddings"]).encode()),
        quality=result["quality"],
        expires_at=now() + timedelta(hours=request.app.state.config.guest_ttl_hours)
        if actor.person.is_ephemeral
        else None,
    )
    db.add(profile)
    await db.flush()
    if attempt.keep_reference_audio:
        if not await consent_active(db, actor.person.id, "reference_audio"):
            raise HTTPException(409, "Consentement extraits retiré")
        for pcm in takes:
            db.add(
                m.VoiceSample(
                    profile_id=profile.id,
                    audio_ciphertext=cipher(request).encrypt(pcm),
                    duration_ms=len(pcm) / 32,
                    retention_until=now() + timedelta(days=request.app.state.config.voice_sample_days),
                )
            )
    await db.delete(attempt)
    db.add(m.WorkerCommand(payload_json={"action": "refresh_person", "person_id": actor.person.id}))
    await audit_person(
        db, actor.person.id, "profile.enrolled", {"profile_id": profile.id, "model_id": profile.model_id}
    )
    await db.commit()
    return {
        "id": profile.id,
        "model_id": profile.model_id,
        "quality": profile.quality,
        "mode": result.get("mode", "production"),
        "reference_audio_retained": attempt.keep_reference_audio,
    }


@router.get("/voice-profiles/me")
async def voice_profiles(db: DB, actor: Actor):
    rows = (await db.scalars(select(m.VoiceProfile).where(m.VoiceProfile.person_id == actor.person.id))).all()
    result = []
    for row in rows:
        samples = (await db.scalars(select(m.VoiceSample).where(m.VoiceSample.profile_id == row.id))).all()
        result.append(
            {
                "id": row.id,
                "model_id": row.model_id,
                "quality": row.quality,
                "expires_at": row.expires_at.isoformat() if row.expires_at else None,
                "samples": [
                    {
                        "id": sample.id,
                        "duration_ms": sample.duration_ms,
                        "retention_until": aware(sample.retention_until).isoformat(),
                    }
                    for sample in samples
                ],
            }
        )
    return result


@router.post("/voice-profiles/{profile_id}/test", response_model=s.VoiceTestResult)
async def test_voice_profile(profile_id: UUID, request: Request, db: DB, actor: Actor, session_id: UUID | None = None):
    request.app.state.limiter.check(f"voice-test:{actor.person.id}", 20, 3600)
    profile = await db.get(m.VoiceProfile, str(profile_id))
    if not profile or profile.person_id != actor.person.id:
        raise HTTPException(404, "Empreinte introuvable")
    consent = await db.get(m.Consent, profile.consent_id)
    if profile.revoked_at or (profile.expires_at and aware(profile.expires_at) <= now()) or not consent or consent.withdrawn_at:
        raise HTTPException(410, "Empreinte expirée ou consentement retiré")
    pcm = bytearray()
    async for chunk in request.stream():
        pcm.extend(chunk)
        if len(pcm) > 10 * 32000:
            raise HTTPException(413, "Test limité à 10 secondes")
    if len(pcm) < 3 * 32000 or len(pcm) % 2:
        raise HTTPException(422, "PCM16 mono 16 kHz de 3 à 10 secondes requis")
    candidate = {"person_id": actor.person.id, "model_id": profile.model_id,
                 "embeddings": json.loads(cipher(request).decrypt(profile.embedding_ciphertext))}
    await db.commit()
    try:
        peer = await personal_compute(request.app, db, actor, session_id)
        result = (await peer.rpc("voice_test", {"pcm": base64.b64encode(pcm).decode(), "candidate": candidate})) if peer else (
            await request.app.state.gpu.probe_voice(bytes(pcm), candidate))
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 409:
            raise HTTPException(409, "Modèle d’empreinte incompatible ; refaites l’enrôlement") from None
        raise HTTPException(503, "Test vocal indisponible") from None
    except httpx.HTTPError:
        raise HTTPException(503, "Test vocal indisponible") from None
    finally:
        pcm.clear()
        candidate.clear()
    # Do not reveal a result if withdrawal/deletion raced the inference RPC.
    await lock_person(db, actor.person.id)
    profile = await db.get(m.VoiceProfile, str(profile_id), populate_existing=True)
    consent = await db.get(m.Consent, profile.consent_id, populate_existing=True) if profile else None
    if not profile or not consent or consent.withdrawn_at or profile.revoked_at or (profile.expires_at and aware(profile.expires_at) <= now()):
        raise HTTPException(410, "Empreinte retirée pendant le test")
    if not worker_compatible(request.app.state.config, result.get("mode")):
        raise HTTPException(503, "Worker de production requis")
    return s.VoiceTestResult.model_validate({key: value for key, value in result.items() if key != "mode"})


@router.get("/voice-samples/{sample_id}")
async def voice_sample(sample_id: UUID, request: Request, db: DB, actor: Actor):
    sample = await db.get(m.VoiceSample, str(sample_id))
    profile = await db.get(m.VoiceProfile, sample.profile_id) if sample else None
    if (
        not sample
        or not profile
        or profile.person_id != actor.person.id
        or aware(sample.retention_until) <= now()
    ):
        raise HTTPException(404, "Extrait introuvable")
    return Response(
        cipher(request).decrypt(sample.audio_ciphertext),
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store", "X-Audio-Format": "pcm16le;rate=16000;channels=1"},
    )


@router.delete("/voice-profiles/{profile_id}", status_code=204)
async def delete_profile(profile_id: UUID, request: Request, db: DB, actor: Actor):
    await lock_person(db, actor.person.id)
    profile = await db.get(m.VoiceProfile, str(profile_id))
    if not profile or profile.person_id != actor.person.id:
        raise HTTPException(404, "Profil introuvable")
    await remember_erasure(db, "profile", [profile.id])
    await db.delete(profile)
    db.add(m.WorkerCommand(payload_json={"action": "revoke_person", "person_id": actor.person.id}))
    await audit_person(db, actor.person.id, "profile.deleted", {"profile_id": str(profile_id)})
    await db.commit()
    try:
        await privacy_control(request.app, {"action": "revoke_person", "person_id": actor.person.id})
    except httpx.HTTPError:
        pass


@router.get("/sessions/{session_id}/events", response_model=list[LedgerEvent])
async def events(
    session_id: UUID,
    db: DB,
    actor: Actor,
    after_seq: int = Query(0, ge=0),
    limit: int = Query(500, ge=1, le=1000),
):
    await session_access(db, str(session_id), actor)
    rows = (
        await db.scalars(
            select(m.SessionEvent)
            .where(m.SessionEvent.session_id == str(session_id), m.SessionEvent.seq > after_seq)
            .order_by(m.SessionEvent.seq)
            .limit(limit)
        )
    ).all()
    return [event_json(row) for row in rows]


@router.get("/sessions/{session_id}/snapshot", response_model=TimelineSnapshot)
async def timeline_snapshot(
    session_id: UUID,
    request: Request,
    db: DB,
    actor: Actor,
    limit: int = Query(500, ge=1, le=1000),
    before_ms: float | None = Query(None, ge=0),
    before_id: UUID | None = None,
    q: str = Query("", max_length=200),
    category: Category | None = None,
    person_id: UUID | None = None,
    unknown_person: bool = False,
):
    await session_access(db, str(session_id), actor)
    request.app.state.limiter.check(f"history:{actor.person.id}", 60, 60)
    session = await lock_session(db, str(session_id))
    # Holding the ledger lock makes the snapshot and its replay cursor atomic.
    filters = [m.Utterance.session_id == session.id, m.Utterance.superseded_by.is_(None)]
    if q.strip():
        filters.append(or_(m.Utterance.text.icontains(q.strip(), autoescape=True), m.Utterance.raw_text.icontains(q.strip(), autoescape=True)))
    if category is not None:
        filters.append(m.Utterance.category == category.value)
    if unknown_person:
        if person_id is not None:
            raise HTTPException(422, "Choisissez une personne ou les répliques sans attribution")
        filters.append(m.Utterance.person_id.is_(None))
    elif person_id is not None:
        filters.append(m.Utterance.person_id == str(person_id))
    count = await db.scalar(select(func.count()).select_from(m.Utterance).where(*filters))
    if (before_ms is None) != (before_id is None):
        raise HTTPException(422, "Curseur historique incomplet")
    if before_ms is not None:
        filters.append(
            or_(
                m.Utterance.start_ms < before_ms,
                and_(m.Utterance.start_ms == before_ms, m.Utterance.id < str(before_id)),
            )
        )
    rows = list(
        (
            await db.scalars(
                select(m.Utterance)
                .where(*filters)
                .order_by(m.Utterance.start_ms.desc(), m.Utterance.id.desc())
                .limit(limit + 1)
            )
        ).all()
    )
    has_older = len(rows) > limit
    rows = rows[:limit]
    sources = (
        (
            await db.scalars(
                select(m.UtteranceSource).where(m.UtteranceSource.utterance_id.in_([row.id for row in rows]))
            )
        ).all()
        if rows
        else []
    )
    by_utterance: dict[str, list[m.UtteranceSource]] = {}
    for source in sources:
        by_utterance.setdefault(source.utterance_id, []).append(source)
    cursor = {"start_ms": rows[-1].start_ms, "utterance_id": rows[-1].id} if has_older else None
    result = {
        "session_id": session.id,
        "session_seq": session.event_seq,
        "total_visible": count,
        "older_cursor": cursor,
        "utterances": [await utterance_json(db, row, by_utterance.get(row.id, [])) for row in reversed(rows)],
    }
    await db.commit()
    return result


@router.get("/sessions/{session_id}/utterances", response_model=list[UtteranceProjection])
async def utterances(
    session_id: UUID,
    db: DB,
    actor: Actor,
    offset: int = Query(0, ge=0),
    limit: int = Query(500, ge=1, le=1000),
):
    await session_access(db, str(session_id), actor)
    rows = (
        await db.scalars(
            select(m.Utterance)
            .where(m.Utterance.session_id == str(session_id))
            .order_by(m.Utterance.start_ms, m.Utterance.id)
            .offset(offset)
            .limit(limit)
        )
    ).all()
    return [await utterance_json(db, row) for row in rows]


@router.get("/sessions/{session_id}/utterances/{utterance_id}/revisions")
async def revisions(session_id: UUID, utterance_id: UUID, db: DB, actor: Actor):
    await session_access(db, str(session_id), actor)
    utterance = await db.get(m.Utterance, str(utterance_id))
    if not utterance or utterance.session_id != str(session_id):
        raise HTTPException(404, "Réplique introuvable")
    rows = (
        await db.scalars(
            select(m.UtteranceRevision)
            .where(m.UtteranceRevision.utterance_id == utterance.id)
            .order_by(m.UtteranceRevision.revision_index)
        )
    ).all()
    return [
        {
            "id": row.id,
            "revision": row.revision_index,
            "source_type": row.source_type,
            "text": row.text,
            "editor_id": row.editor_id,
            "model_id": row.model_id,
            "metadata": row.metadata_json,
            "created_at": row.created_at.isoformat(),
        }
        for row in rows
    ]


@router.patch("/sessions/{session_id}/utterances/{utterance_id}")
async def correct(session_id: UUID, utterance_id: UUID, data: s.Correction, db: DB, actor: Actor):
    session, _, _ = await session_access(db, str(session_id), actor, True)
    await lock_session(db, session.id)
    utterance = await db.get(m.Utterance, str(utterance_id), populate_existing=True)
    if not utterance or utterance.session_id != session.id:
        raise HTTPException(404, "Réplique introuvable")
    if utterance.revision != data.expected_revision:
        raise HTTPException(409, "Cette réplique a changé ; rechargez avant correction")
    person_id = str(data.person_id) if data.person_id else None
    character_id = str(data.character_id) if data.character_id else None
    await validate_attribution(db, session, person_id, character_id)
    previous = await utterance_json(db, utterance)
    utterance.revision += 1
    utterance.text, utterance.person_id, utterance.character_id = data.text, person_id, character_id
    utterance.category, utterance.status = data.category, "HUMAN_CORRECTED"
    utterance.human_locked_at, utterance.needs_review = now(), False
    db.add(
        m.UtteranceRevision(
            utterance_id=utterance.id,
            source_type="human",
            text=data.text,
            editor_id=actor.user_id,
            revision_index=utterance.revision,
            metadata_json={"previous": previous, "reason": data.reason, "editor_person_id": actor.person.id},
        )
    )
    await db.flush()
    projection = await utterance_json(db, utterance)
    await registry_for(db).transcript(db, session, utterance)
    await append_event(
        db,
        session.id,
        "utterance.corrected",
        {"utterance": projection},
        f"human:{utterance.id}:{utterance.revision}",
    )
    await db.commit()
    return projection


@router.post("/sessions/{session_id}/utterances/{utterance_id}/attribution-report")
async def report_attribution(session_id: UUID, utterance_id: UUID, data: s.AttributionReport,
                             request: Request, db: DB, actor: Actor):
    request.app.state.limiter.check(f"attribution-report:{actor.person.id}", 30, 3600)
    session, _, _ = await session_access(db, str(session_id), actor)
    await lock_session(db, session.id)
    utterance = await db.get(m.Utterance, str(utterance_id), populate_existing=True)
    if not utterance or utterance.session_id != session.id:
        raise HTTPException(404, "Réplique introuvable")
    if utterance.person_id != actor.person.id:
        raise HTTPException(403, "Vous pouvez contester uniquement une attribution à votre personne")
    if utterance.revision != data.expected_revision or utterance.status == "PARTIAL":
        raise HTTPException(409, "Attendez la finale ou rechargez cette réplique")
    previous = await utterance_json(db, utterance)
    utterance.revision += 1
    # A participant can reject their own identity, never rewrite text or assign
    # another person. Freeze the finalized projection until a manager reviews it.
    utterance.person_id, utterance.character_id = None, None
    utterance.status, utterance.needs_review = "HUMAN_CORRECTED", True
    utterance.human_locked_at = now()
    db.add(m.UtteranceRevision(
        utterance_id=utterance.id, source_type="participant_report", text=utterance.text,
        editor_id=actor.user_id, revision_index=utterance.revision,
        metadata_json={"previous": previous, "reason": "Ce n’est pas moi", "editor_person_id": actor.person.id},
    ))
    await db.flush()
    projection = await utterance_json(db, utterance)
    await append_event(db, session.id, "utterance.corrected", {"utterance": projection, "attribution_disputed": True},
                       f"participant-report:{utterance.id}:{utterance.revision}")
    await db.commit()
    return projection


@router.get("/sessions/{session_id}/export")
async def export(session_id: UUID, request: Request, db: DB, actor: Actor, format: Literal["json", "md", "txt"] = "json"):
    await export_access(db, str(session_id), actor)
    request.app.state.limiter.check(f"exports:{actor.person.id}", 6, 60)
    slots = request.app.state.export_slots
    if slots.locked():
        raise HTTPException(429, "Deux exports sont déjà en cours ; réessayez", headers={"Retry-After": "3"})
    await slots.acquire()
    return ExportResponse(export_chunks(request.app, str(session_id), actor, format, session_json), slots, session_id, format)


@router.delete("/sessions/{session_id}/retained-audio", status_code=204)
async def purge_audio(session_id: UUID, db: DB, actor: Actor):
    await session_access(db, str(session_id), actor, True)
    session = await lock_session(db, str(session_id))
    session.settings_json = {**session.settings_json, "retain_audio": False}
    session.version += 1
    ids = list((await db.scalars(select(m.RetainedAudio.id).where(m.RetainedAudio.session_id == str(session_id)))).all())
    await remember_erasure(db, "audio", ids)
    await db.execute(delete(m.RetainedAudio).where(m.RetainedAudio.session_id == str(session_id)))
    await append_event(db, str(session_id), "audio.deleted", {}, f"purge:{secret()}")
    await db.commit()


@router.get("/sessions/{session_id}/retained-audio")
async def audio_chunks(session_id: UUID, db: DB, actor: Actor,
                       limit: int = Query(100, ge=1, le=200),
                       after_ms: float | None = Query(None, ge=0), after_id: UUID | None = None):
    await session_access(db, str(session_id), actor)
    if (after_ms is None) != (after_id is None):
        raise HTTPException(422, "Curseur audio incomplet")
    filters = [m.RetainedAudio.session_id == str(session_id), m.RetainedAudio.retention_until > now()]
    if after_ms is not None:
        filters.append(or_(m.RetainedAudio.start_ms > after_ms,
                           and_(m.RetainedAudio.start_ms == after_ms, m.RetainedAudio.id > str(after_id))))
    rows = (
        await db.scalars(
            select(m.RetainedAudio)
            .where(*filters)
            .order_by(m.RetainedAudio.start_ms, m.RetainedAudio.id)
            .limit(limit)
        )
    ).all()
    return [
        {
            "id": row.id,
            "device_id": row.device_id,
            "start_ms": row.start_ms,
            "end_ms": row.end_ms,
            "expires_at": aware(row.retention_until).isoformat(),
        }
        for row in rows
    ]


@router.get("/sessions/{session_id}/retained-audio/{chunk_id}")
async def audio_chunk(session_id: UUID, chunk_id: UUID, request: Request, db: DB, actor: Actor):
    await session_access(db, str(session_id), actor)
    chunk = await db.get(m.RetainedAudio, str(chunk_id))
    if not chunk or chunk.session_id != str(session_id) or aware(chunk.retention_until) <= now():
        raise HTTPException(404, "Audio introuvable")
    return Response(
        cipher(request).decrypt(chunk.audio_ciphertext),
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store", "X-Audio-Format": "pcm16le;rate=16000;channels=1"},
    )


async def service_auth(request: Request):
    import secrets

    token = request.headers.get("Authorization", "")
    expected = "Bearer " + request.app.state.config.service_secret
    if not request.app.state.config.service_secret or not secrets.compare_digest(token, expected):
        raise HTTPException(401, "Authentification de service requise")


@internal.post("/worker-events", dependencies=[Depends(service_auth)])
async def worker_events(data: WorkerEvent, db: DB):
    if await was_erased(db, data):
        return {"ack": data.idempotency_key, "disposition": "erased", "session_seq": None}
    try:
        session = await lock_session(db, str(data.session_id))
    except HTTPException as error:
        if error.status_code == 404 and await was_erased(db, data):
            return {"ack": data.idempotency_key, "disposition": "erased", "session_seq": None}
        raise
    if await was_erased(db, data):
        await db.commit()
        return {"ack": data.idempotency_key, "disposition": "erased", "session_seq": None}
    event = await ingest_worker(db, data, session)
    await db.commit()
    return {"ack": data.idempotency_key, "session_seq": event.seq, "event_id": event.id}


@router.get("/health/gpu")
async def gpu_health(request: Request, actor: Actor):
    health = effective_health(request.app.state.config, await request.app.state.gpu.health())
    health["vm_metrics"] = {**process_metrics(), "active_audio_devices": len(request.app.state.audio_devices)}
    return health


@router.get("/admin/status")
async def admin_status(request: Request, db: DB, actor: Actor):
    if not actor.user or not actor.user.is_admin:
        raise HTTPException(403, "Opérateur requis")
    return {
        "app_mode": request.app.state.config.app_mode,
        "gpu": await request.app.state.gpu.health(),
        "database": "connected",
        "raw_session_audio_default": False,
        "privacy": {
            "pending_worker_commands": await db.scalar(select(func.count()).select_from(m.WorkerCommand)),
            "failure": request.app.state.privacy_failure,
        },
    }
