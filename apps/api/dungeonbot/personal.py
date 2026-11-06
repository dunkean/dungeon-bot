import asyncio
import base64
import json
from typing import Literal

from argon2.exceptions import VerificationError
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import Field
from sqlalchemy import or_, select

from . import models as m
from .privacy import affected_material, erase_person, lock_person
from .routes import DB, Actor, cipher, person_json
from .schemas import Input
from .security import now, password_hasher

router = APIRouter(prefix="/api/v1/me")


class EraseMe(Input):
    confirmation: Literal["SUPPRIMER"]
    password: str = Field("", max_length=128)


@router.get("/deletion-preview")
async def deletion_preview(db: DB, actor: Actor):
    owned = list((await db.scalars(select(m.Campaign).where(m.Campaign.owner_user_id == actor.user_id))).all()) if actor.user else []
    streams, utterances, _ = await affected_material(db, actor.person.id)
    return {
        "owned_campaigns": [{"id": row.id, "name": row.name} for row in owned],
        "affected_utterances": len(utterances), "affected_microphones": len(streams),
        "mixed_material_policy": "Toutes les répliques issues des micros qui vous incluaient sont effacées, même si d'autres personnes y parlaient.",
        "worker_purge": "Les moteurs sont purgés dans les secondes suivantes lorsqu'ils sont disponibles, sinon à leur reconnexion. L'ancien journal ne peut pas restaurer les données effacées.",
        "backups": "Les sauvegardes expirent selon la politique de l'opérateur ; toute restauration doit réappliquer le registre d'effacement avant réouverture.",
    }


@router.get("/export")
async def personal_export(request: Request, db: DB, actor: Actor):
    request.app.state.limiter.check(f"personal-export:{actor.person.id}", 5, 3600)
    profiles = list((await db.scalars(select(m.VoiceProfile).where(
        m.VoiceProfile.person_id == actor.person.id, m.VoiceProfile.revoked_at.is_(None),
        m.VoiceProfile.expires_at.is_(None) | (m.VoiceProfile.expires_at > now()),
    ))).all())
    voices = []
    for profile in profiles:
        samples = list((await db.scalars(select(m.VoiceSample).where(
            m.VoiceSample.profile_id == profile.id, m.VoiceSample.retention_until > now(),
        ))).all())
        voices.append({
            "id": profile.id, "model_id": profile.model_id, "quality": profile.quality,
            "embeddings": json.loads(cipher(request).decrypt(profile.embedding_ciphertext)),
            "expires_at": profile.expires_at.isoformat() if profile.expires_at else None,
            "reference_samples": [{"id": sample.id, "duration_ms": sample.duration_ms,
                "format": "pcm16le;rate=16000;channels=1",
                "pcm_base64": base64.b64encode(cipher(request).decrypt(sample.audio_ciphertext)).decode(),
                "retention_until": sample.retention_until.isoformat()} for sample in samples],
        })
    consents = list((await db.scalars(select(m.Consent).where(m.Consent.person_id == actor.person.id))).all())
    participants = list((await db.scalars(select(m.SessionParticipant).where(m.SessionParticipant.person_id == actor.person.id))).all())
    utterances = list((await db.scalars(select(m.Utterance).where(m.Utterance.person_id == actor.person.id))).all())
    from .assistant_data import memory_json
    from .chat import messages_json
    from .knowledge import job_json
    from .messages import message_json
    messages = (await db.scalars(select(m.PrivateMessage).where(or_(
        m.PrivateMessage.sender_person_id == actor.person.id,
        m.PrivateMessage.recipient_person_id == actor.person.id,
    )).order_by(m.PrivateMessage.created_at, m.PrivateMessage.id))).all()
    # A secret group save holds every player's roll: it stays out of any personal export.
    chat = (await db.scalars(select(m.ChatMessage).where(m.ChatMessage.kind != "save", or_(
        m.ChatMessage.sender_person_id == actor.person.id,
        m.ChatMessage.id.in_(select(m.ChatRecipient.message_id).where(m.ChatRecipient.person_id == actor.person.id))),
    ).order_by(m.ChatMessage.session_id, m.ChatMessage.seq))).all()
    content = {
        "schema_version": 1, "person": person_json(actor.person),
        "account": {"email": actor.user.email, "created_at": actor.user.created_at.isoformat()} if actor.user else None,
        "consents": [{"scope": row.scope, "version": row.version, "granted_at": row.granted_at.isoformat(),
            "withdrawn_at": row.withdrawn_at.isoformat() if row.withdrawn_at else None,
            "legal_text_hash": row.legal_text_hash} for row in consents],
        "voice_profiles": voices,
        "private_messages": [message_json(row) for row in messages],
        "chat_messages": await messages_json(db, chat),
        "private_agent_questions": [job_json(row) for row in (await db.scalars(select(m.KnowledgeJob).where(
            m.KnowledgeJob.person_id == actor.person.id, m.KnowledgeJob.visibility == "private")
            .order_by(m.KnowledgeJob.created_at, m.KnowledgeJob.id))).all()],
        "authored_campaign_memories": [item for item in [await memory_json(db, row) for row in
            (await db.scalars(select(m.CampaignMemory).where(m.CampaignMemory.author_person_id == actor.person.id))).all()]
            if item is not None],
        "character_sheets": [{"character_id": char.id, "data": sheet.data_json} for char, sheet in
            (await db.execute(select(m.Character, m.CharacterSheet).join(m.CharacterSheet,
                m.CharacterSheet.character_id == m.Character.id).where(m.Character.owner_person_id == actor.person.id))).all()],
        "participation": [{"session_id": row.session_id, "role": row.role, "joined_at": row.joined_at.isoformat(),
            "left_at": row.left_at.isoformat() if row.left_at else None, "character_id": row.character_id} for row in participants],
        "identified_utterances": [{"id": row.id, "session_id": row.session_id, "text": row.text,
            "raw_text": row.raw_text, "start_ms": row.start_ms, "end_ms": row.end_ms, "category": row.category} for row in utterances],
        "scope_note": "Les voix mélangées d'autres personnes ne sont pas jointes. Les répliques inconnues ne peuvent pas être attribuées individuellement avec certitude.",
    }
    return Response(json.dumps(content, ensure_ascii=False), media_type="application/json", headers={
        "Content-Disposition": 'attachment; filename="dungeonbot-personal-data.json"', "Cache-Control": "no-store",
    })


@router.delete("", status_code=204)
async def delete_me(data: EraseMe, request: Request, response: Response, db: DB, actor: Actor):
    request.app.state.limiter.check(f"personal-delete:{actor.person.id}", 5, 300)
    person_id, user_id = actor.person.id, actor.user_id
    await lock_person(db, person_id)
    if actor.user:
        user = await db.scalar(select(m.User).where(m.User.id == user_id).with_for_update())
        if not user:
            raise HTTPException(410, "Compte effacé")
        try:
            await asyncio.to_thread(password_hasher.verify, user.password_hash, data.password)
        except VerificationError:
            raise HTTPException(401, "Mot de passe incorrect") from None
        owned = await db.scalar(select(m.Campaign.id).where(m.Campaign.owner_user_id == user_id).limit(1))
        if owned:
            raise HTTPException(409, "Transférez ou supprimez vos campagnes avant d'effacer votre compte")
    await erase_person(db, person_id, user_id)
    await db.commit()
    for cookie in ("db_session", "db_csrf"):
        response.delete_cookie(cookie, path="/", secure=request.app.state.config.cookie_secure, samesite="strict")
