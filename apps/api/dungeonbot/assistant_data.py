"""Bounded source validation and memory projections, without inference or auth imports."""
from dungeonbot_knowledge.scenario import tokens
from fastapi import HTTPException
from sqlalchemy import delete, or_, select

from . import models as m
from .consent_checks import check_device_consents


async def allowed_utterance(db, row):
    if not row or row.status == "PARTIAL" or row.superseded_by:
        return False
    sources = (await db.scalars(select(m.UtteranceSource).where(m.UtteranceSource.utterance_id == row.id))).all()
    try:
        for source in sources:
            device = await db.get(m.CaptureDevice, source.stream_id, populate_existing=True)
            if not device:
                return False
            await check_device_consents(db, device)
    except HTTPException:
        return False
    return True


async def material(db, session_id, limit=80):
    rows = (await db.scalars(select(m.Utterance).where(m.Utterance.session_id == session_id,
        m.Utterance.status != "PARTIAL", m.Utterance.superseded_by.is_(None))
        .order_by(m.Utterance.start_ms.desc(), m.Utterance.id).limit(limit))).all()
    return [{"id": r.id, "revision": r.revision, "text": (r.text or r.raw_text)[:2000],
             "needs_review": r.needs_review, "person_id": r.person_id, "start_ms": r.start_ms}
            for r in reversed(rows) if await allowed_utterance(db, r)]


async def evidence(db, campaign_id, ref, chain=()):
    kind, identifier = ref["kind"], ref["id"]
    if kind == "utterance":
        row = await db.get(m.Utterance, identifier, populate_existing=True)
        session = await db.get(m.Session, row.session_id) if row else None
        if not session or session.campaign_id != campaign_id or str(row.revision) != ref["revision"] or not await allowed_utterance(db, row):
            return None
        return {**ref, "label": "Réplique de la table", "text": (row.text or row.raw_text)[:2000]}
    if kind == "document":
        row = await db.get(m.ScenarioDocument, identifier, populate_existing=True)
        scenario = await db.get(m.Scenario, row.scenario_id) if row else None
        if not scenario or scenario.campaign_id != campaign_id or row.revision != ref["revision"]:
            return None
        lines = row.text.splitlines()
        start, end = ref.get("line_start", 1), ref.get("line_end", min(len(lines), 10))
        if not 1 <= start <= end <= len(lines):
            return None
        return {**ref, "label": row.filename, "line_start": start, "line_end": end,
                "text": "\n".join(lines[start-1:end])[:3000]}
    if kind == "memory":
        if identifier in chain or len(chain) >= 4:
            return None
        row = await db.get(m.CampaignMemory, identifier, populate_existing=True)
        if not row or row.campaign_id != campaign_id or str(row.version) != ref["revision"] or row.status == "rejected":
            return None
        for source in row.sources_json:
            if not await evidence(db, campaign_id, source, (*chain, identifier)):
                return None
        return {**ref, "label": row.title, "text": row.body[:3000]}
    return None


async def validated_sources(db, campaign_id, refs):
    result = []
    for ref in refs:
        found = await evidence(db, campaign_id, ref)
        if found is None:
            raise HTTPException(409, "Une source a changé ou n’est plus accessible ; actualisez la proposition")
        result.append(found)
    return result


async def memory_json(db, row, manager=False):
    sources = []
    for ref in row.sources_json:
        found = await evidence(db, row.campaign_id, ref, (row.id,))
        if not found:
            return ({"id": row.id, "version": row.version, "stale": True, "kind": row.kind,
                     "title": "Source modifiée ou retirée", "body": "Cette note doit être supprimée ou recréée à partir de sources actuelles.",
                     "status": "stale", "visibility": "gm", "sources": [], "aliases": [], "recipient_ids": []}
                    if manager else None)
        sources.append(found)
    result = {"id": row.id, "version": row.version, "stale": False, "title": row.title,
              "body": row.body, "kind": row.kind, "status": row.status,
              "aliases": row.aliases_json if row.kind == "lexicon" else [],
              "sources": sources if manager else [], "visibility": row.visibility,
              "source_session_id": row.source_session_id, "updated_at": row.updated_at.isoformat()}
    if manager:
        result["recipient_ids"] = list((await db.scalars(select(m.MemoryRecipient.person_id)
            .where(m.MemoryRecipient.memory_id == row.id))).all())
    return result


async def memories(db, campaign_id, *, person_id=None, manager=False, limit=200, search=""):
    query = select(m.CampaignMemory).where(m.CampaignMemory.campaign_id == campaign_id)
    if not manager:
        query = query.where(m.CampaignMemory.status.in_(["confirmed", "rumor"]), or_(
            m.CampaignMemory.visibility == "table",
            (m.CampaignMemory.visibility == "selected") & m.CampaignMemory.id.in_(
                select(m.MemoryRecipient.memory_id).where(m.MemoryRecipient.person_id == person_id))))
    rows = (await db.scalars(query.order_by(m.CampaignMemory.updated_at.desc(), m.CampaignMemory.id).limit(1000 if search.strip() else limit))).all()
    if search.strip():
        terms = set(tokens(search[:2000]))
        ranked = [(len(terms & set(tokens(row.title + " " + row.body))), row) for row in rows]
        rows = [row for score, row in sorted(ranked, key=lambda pair: -pair[0]) if score][:limit]
    items = [await memory_json(db, row, manager) for row in rows]
    return [item for item in items if item is not None]


async def purge_material(db, utterance_ids=(), session_ids=(), *, memory_ids=(), document_ids=()):
    """Remove approved derived text too, including notes copied into other sessions."""
    campaigns = set((await db.scalars(select(m.Session.campaign_id).where(m.Session.id.in_(session_ids)))).all())
    if memory_ids:
        campaigns.update((await db.scalars(select(m.CampaignMemory.campaign_id).where(m.CampaignMemory.id.in_(memory_ids)))).all())
    if document_ids:
        campaigns.update((await db.scalars(select(m.Scenario.campaign_id).join(m.ScenarioDocument,
            m.ScenarioDocument.scenario_id == m.Scenario.id).where(m.ScenarioDocument.id.in_(document_ids)))).all())
    rows = list((await db.scalars(select(m.CampaignMemory).where(m.CampaignMemory.campaign_id.in_(campaigns)))).all())
    erased, targets = set(memory_ids), set(utterance_ids)
    while True:
        found = {row.id for row in rows if row.id not in erased and any(
            (ref["kind"] == "utterance" and ref["id"] in targets) or (ref["kind"] == "memory" and ref["id"] in erased)
            or (ref["kind"] == "document" and ref["id"] in document_ids)
            for ref in row.sources_json)}
        if not found:
            break
        erased.update(found)
    if erased:
        await db.execute(delete(m.CampaignMemory).where(m.CampaignMemory.id.in_(erased)))
    states = (await db.scalars(select(m.AssistantState).join(m.Session, m.Session.id == m.AssistantState.session_id)
        .where(m.Session.campaign_id.in_(campaigns)))).all()
    for state in states:
        state.recap_json = None
        state.recap_version += 1
        state.decisions_json = {}
        state.version += 1


async def public_lexicon(db, campaign_id):
    rows = (await db.scalars(select(m.CampaignMemory).where(m.CampaignMemory.campaign_id == campaign_id,
        m.CampaignMemory.kind == "lexicon", m.CampaignMemory.status == "confirmed",
        m.CampaignMemory.visibility == "table").limit(100))).all()
    # Only manually authored lexemes enter automatic correction, never stale extracted data.
    return [{"title": row.title, "aliases": row.aliases_json} for row in rows if not row.sources_json]
