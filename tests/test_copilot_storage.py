"""Real SQLite queries/FKs/DDL. Async facade has no sockets or inference service."""
import importlib.util
import unittest
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from dungeonbot import models as m
from dungeonbot.assistant_data import (
    allowed_utterance,
    evidence,
    material,
    memories,
    public_lexicon,
    purge_material,
)
from sqlalchemy import create_engine, delete, inspect, select, text, update
from sqlalchemy.orm import Session

TABLES = {"campaign_memories", "memory_recipients", "assistant_states"}


def drive(coroutine):
    try:
        coroutine.send(None)
    except StopIteration as result:
        return result.value
    finally:
        coroutine.close()
    raise AssertionError("Unexpected external I/O in storage fixture")


class DirectDB:
    def __init__(self, db):
        self.db = db

    async def get(self, *args, **kwargs):
        return self.db.get(*args, **kwargs)

    async def scalar(self, query):
        return self.db.scalar(query)

    async def scalars(self, query):
        return self.db.scalars(query)

    async def execute(self, query):
        return self.db.execute(query)


class CopilotStorageTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        with self.engine.begin() as connection:
            connection.execute(text("PRAGMA foreign_keys=ON"))
        m.Base.metadata.create_all(self.engine)
        self.db = Session(self.engine, expire_on_commit=False)
        self.async_db = DirectDB(self.db)
        user = m.User(email="md@example.test", password_hash="unused")
        self.db.add(user)
        self.db.flush()
        self.campaign = m.Campaign(owner_user_id=user.id, name="Valombre")
        self.other_campaign = m.Campaign(owner_user_id=user.id, name="Other")
        self.people = [m.Person(display_name=name) for name in ["MD", "Alice", "Bob", "Provider"]]
        self.db.add_all([self.campaign, self.other_campaign, *self.people])
        self.db.flush()
        self.session = m.Session(campaign_id=self.campaign.id, title="First")
        self.next_session = m.Session(campaign_id=self.campaign.id, title="Next")
        self.db.add_all([self.session, self.next_session])
        self.db.flush()
        self.participant = m.SessionParticipant(session_id=self.session.id, person_id=self.people[1].id, is_player=True)
        self.db.add(self.participant)
        self.db.flush()
        self.device = m.CaptureDevice(session_id=self.session.id, owner_participant_id=self.participant.id, name="Mic")
        self.db.add(self.device)
        self.db.flush()
        self.db.add(m.CaptureDevicePerson(device_id=self.device.id, participant_id=self.participant.id))
        self.consent = m.Consent(person_id=self.people[1].id, scope="capture", legal_text_hash="fixture")
        self.utterance = m.Utterance(session_id=self.session.id, start_ms=0, end_ms=1000, status="FINAL_ASR",
            text="Nous promettons de retrouver Néra.", raw_text="Nous promettons de retrouver Néra.", revision=1, needs_review=False)
        self.db.add_all([self.consent, self.utterance])
        self.db.flush()
        self.db.add(m.UtteranceSource(utterance_id=self.utterance.id, stream_id=self.device.id,
            source_start_sample=0, source_end_sample=16000))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def note(self, title="A note", visibility="gm", status="confirmed", sources=None, kind="fact", session=None):
        row = m.CampaignMemory(campaign_id=self.campaign.id, source_session_id=(session or self.session).id,
            author_person_id=self.people[0].id, client_id=m.uid(), title=title, body="CONFIDENTIAL " + title,
            visibility=visibility, status=status, sources_json=sources or [], kind=kind)
        self.db.add(row)
        self.db.flush()
        return row

    def ref(self):
        return {"kind": "utterance", "id": self.utterance.id, "revision": "1"}

    def test_private_selected_public_and_rejected_views_use_actual_sql(self):
        self.note("MD only")
        self.note("Table", visibility="table")
        self.note("Rejected", visibility="table", status="rejected")
        selected = self.note("Alice", visibility="selected", sources=[self.ref()])
        self.db.add(m.MemoryRecipient(memory_id=selected.id, person_id=self.people[1].id))
        self.db.commit()
        for index, expected in [(1, {"Table", "Alice"}), (2, {"Table"})]:
            visible = drive(memories(self.async_db, self.campaign.id, person_id=self.people[index].id))
            self.assertEqual({n["title"] for n in visible}, expected)
            self.assertTrue(all(n["sources"] == [] for n in visible))
        self.assertEqual(len(drive(memories(self.async_db, self.campaign.id, manager=True))), 4)
        self.assertEqual(self.db.scalars(select(m.SessionEvent)).all(), [])
        self.assertEqual(self.db.scalars(select(m.OutboxEvent)).all(), [])

    def test_changed_deleted_partial_and_superseded_sources_never_release_cached_text(self):
        self.note("Derived", visibility="table", sources=[self.ref()])
        self.db.commit()
        self.assertIsNotNone(drive(evidence(self.async_db, self.campaign.id, self.ref())))
        self.assertIsNone(drive(evidence(self.async_db, self.other_campaign.id, self.ref())))
        self.utterance.revision = 2
        self.db.commit()
        self.assertEqual(drive(memories(self.async_db, self.campaign.id, person_id=self.people[1].id)), [])
        manager = drive(memories(self.async_db, self.campaign.id, manager=True))[0]
        self.assertTrue(manager["stale"])
        self.assertNotIn("CONFIDENTIAL", str(manager))
        self.utterance.revision, self.utterance.status = 1, "PARTIAL"
        self.db.commit()
        self.assertIsNone(drive(evidence(self.async_db, self.campaign.id, self.ref())))
        self.db.execute(delete(m.Utterance).where(m.Utterance.id == self.utterance.id))
        self.db.commit()
        self.assertIsNone(drive(evidence(self.async_db, self.campaign.id, self.ref())))

    def test_withdrawn_consent_blocks_sources_before_background_erasure(self):
        self.note("Derived", visibility="table", sources=[self.ref()])
        self.db.commit()
        self.assertEqual(len(drive(material(self.async_db, self.session.id))), 1)
        self.consent.withdrawn_at = m.now()
        self.db.commit()
        self.assertFalse(drive(allowed_utterance(self.async_db, self.utterance)))
        self.assertEqual(drive(material(self.async_db, self.session.id)), [])
        self.assertEqual(drive(memories(self.async_db, self.campaign.id, person_id=self.people[1].id)), [])

    def test_document_revision_and_deleted_document_invalidate_derived_memory(self):
        scenario = m.Scenario(campaign_id=self.campaign.id, title="Secret")
        self.db.add(scenario)
        self.db.flush()
        doc = m.ScenarioDocument(scenario_id=scenario.id, filename="secret.md", text="A\nB\nC", revision="a", index_json={})
        self.db.add(doc)
        self.db.flush()
        ref = {"kind": "document", "id": doc.id, "revision": "a", "line_start": 2, "line_end": 3}
        self.note("Sourced", visibility="table", sources=[ref])
        self.db.commit()
        self.assertEqual(drive(evidence(self.async_db, self.campaign.id, ref))["text"], "B\nC")
        self.assertIsNone(drive(evidence(self.async_db, self.campaign.id, {**ref, "line_end": 4})))
        doc.revision = "b"
        self.db.commit()
        self.assertEqual(drive(memories(self.async_db, self.campaign.id, person_id=self.people[1].id)), [])
        drive(purge_material(self.async_db, document_ids=[doc.id]))
        self.db.commit()
        self.assertEqual(self.db.scalars(select(m.CampaignMemory)).all(), [])
        self.db.execute(delete(m.ScenarioDocument).where(m.ScenarioDocument.id == doc.id))
        self.db.commit()
        self.assertIsNone(drive(evidence(self.async_db, self.campaign.id, ref)))

    def test_erasure_removes_transitive_memories_across_sessions_and_clears_recap(self):
        parent = self.note("First", sources=[self.ref()])
        child = self.note("Next", session=self.next_session, sources=[{"kind":"memory", "id":parent.id, "revision":"1"}])
        manual = self.note("Manual", session=self.next_session)
        self.db.add(m.AssistantState(session_id=self.next_session.id, recap_json={"secret":"derived"}))
        self.db.commit()
        erased_ids = {parent.id, child.id}
        drive(purge_material(self.async_db, [self.utterance.id], [self.session.id]))
        self.db.commit()
        ids = set(self.db.scalars(select(m.CampaignMemory.id)).all())
        self.assertTrue(erased_ids.isdisjoint(ids))
        self.assertIn(manual.id, ids)
        self.assertIsNone(self.db.get(m.AssistantState, self.next_session.id).recap_json)

    def test_cascade_and_version_lease(self):
        parent = self.note("Authored without a recording")
        child = self.note("Copied later", session=self.next_session, sources=[{"kind":"memory","id":parent.id,"revision":"1"}])
        child.author_person_id = self.people[2].id
        self.db.commit()
        child_id = child.id
        drive(purge_material(self.async_db, memory_ids=[parent.id]))
        self.db.commit()
        self.assertIsNone(self.db.get(m.CampaignMemory, child_id))
        row = self.note("Versioned")
        self.db.add(m.MemoryRecipient(memory_id=row.id, person_id=self.people[1].id))
        self.db.commit()
        statement = update(m.CampaignMemory).where(m.CampaignMemory.id == row.id, m.CampaignMemory.version == 1).values(version=2).returning(m.CampaignMemory.id)
        self.assertEqual(self.db.execute(statement).scalar_one(), row.id)
        self.assertIsNone(self.db.execute(statement).scalar_one_or_none())
        self.db.execute(delete(m.Session).where(m.Session.id == self.session.id))
        self.db.commit()
        self.assertEqual(self.db.scalars(select(m.CampaignMemory)).all(), [])
        self.assertEqual(self.db.scalars(select(m.MemoryRecipient)).all(), [])

    def test_only_confirmed_public_manual_lexicon_is_used(self):
        for title, visibility, status in [("Public", "table", "confirmed"), ("Secret", "gm", "confirmed"), ("Rumor", "table", "rumor")]:
            row = self.note(title, visibility=visibility, status=status, kind="lexicon")
            row.aliases_json = [title + " alias"]
        self.db.commit()
        self.assertEqual([entry["title"] for entry in drive(public_lexicon(self.async_db, self.campaign.id))], ["Public"])

    def test_search_reaches_older_notes_and_normalizes_accents_without_exposing_secrets(self):
        self.note("Promesse à Néra", visibility="table")
        self.note("Secret de Néra", visibility="gm")
        for i in range(205):
            self.note(f"Autre note {i}", visibility="table")
        self.db.commit()
        normal = drive(memories(self.async_db, self.campaign.id, person_id=self.people[1].id))
        self.assertEqual(len(normal), 200)
        self.assertNotIn("Promesse à Néra", {n["title"] for n in normal})
        found = drive(memories(self.async_db, self.campaign.id, person_id=self.people[1].id, search="Nera"))
        self.assertEqual([n["title"] for n in found], ["Promesse à Néra"])

    def test_migration_columns_and_rollback(self):
        engine = create_engine("sqlite://")
        path = Path(__file__).resolve().parents[1] / "apps/api/migrations/versions/a6e07459fddd_gm_assistant.py"
        spec = importlib.util.spec_from_file_location("assistant_migration", path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        with engine.begin() as connection:
            m.Base.metadata.create_all(connection, tables=[t for t in m.Base.metadata.sorted_tables if t.name not in TABLES])
            migration.op = Operations(MigrationContext.configure(connection))
            migration.upgrade()
            for name in TABLES:
                columns = {c["name"]:c for c in inspect(connection).get_columns(name)}
                model = m.Base.metadata.tables[name]
                self.assertEqual(set(columns), set(model.columns.keys()))
                for column in model.columns:
                    self.assertEqual(columns[column.name]["nullable"], column.nullable)
            migration.downgrade()
            self.assertTrue(TABLES.isdisjoint(inspect(connection).get_table_names()))
        engine.dispose()


if __name__ == "__main__":
    unittest.main()
