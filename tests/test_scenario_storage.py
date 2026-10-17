"""Real SQLite storage/foreign keys and Alembic DDL without ASGI dependencies."""
import importlib.util
import unittest
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from dungeonbot import models as m
from sqlalchemy import create_engine, delete, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

TABLES = {"scenarios", "scenario_documents", "session_scenarios", "private_messages"}


class ScenarioStorageTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        with self.engine.begin() as connection:
            connection.execute(text("PRAGMA foreign_keys=ON"))
        m.Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        user = m.User(email="gm@example.org", password_hash="unused")
        self.db.add(user)
        self.db.flush()
        campaign = m.Campaign(owner_user_id=user.id, name="Test")
        self.db.add(campaign)
        self.db.flush()
        session = m.Session(campaign_id=campaign.id, title="Test")
        self.people = [m.Person(display_name=name) for name in ["MD", "Alice", "Bob", "GPU"]]
        self.db.add_all([session, *self.people])
        self.db.flush()
        self.session_id, self.campaign_id = session.id, campaign.id
        self.person_ids = [p.id for p in self.people]
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_message_visibility_uses_actual_sql_predicate(self):
        gm, alice, bob, gpu = self.person_ids
        for recipient in [alice, bob]:
            self.db.add(m.PrivateMessage(session_id=self.session_id, sender_person_id=gm,
                recipient_person_id=recipient, body="Secret pour " + recipient, client_id=m.uid()))
        self.db.commit()
        def visible(person):
            return list(self.db.scalars(select(m.PrivateMessage).where(
                m.PrivateMessage.session_id == self.session_id, m.PrivateMessage.visible_to(person))))
        self.assertEqual(len(visible(gm)), 2)
        self.assertEqual(len(visible(alice)), 1)
        self.assertEqual(visible(alice)[0].recipient_person_id, alice)
        self.assertEqual(len(visible(bob)), 1)
        self.assertEqual(visible(gpu), [])
        self.assertEqual(self.db.scalars(select(m.SessionEvent)).all(), [])
        self.assertEqual(self.db.scalars(select(m.OutboxEvent)).all(), [])

    def test_message_idempotency_constraint_and_person_erasure(self):
        gm, alice, *_ = self.person_ids
        client_id = m.uid()
        self.db.add(m.PrivateMessage(session_id=self.session_id, sender_person_id=gm,
            recipient_person_id=alice, body="Secret", client_id=client_id))
        self.db.commit()
        self.db.add(m.PrivateMessage(session_id=self.session_id, sender_person_id=gm,
            recipient_person_id=alice, body="Duplicate", client_id=client_id))
        with self.assertRaises(IntegrityError):
            self.db.commit()
        self.db.rollback()
        self.db.execute(delete(m.Person).where(m.Person.id == alice))
        self.db.commit()
        self.assertEqual(self.db.scalars(select(m.PrivateMessage)).all(), [])

    def test_scenario_delete_removes_documents_and_detaches_progress(self):
        scenario = m.Scenario(campaign_id=self.campaign_id, title="Private")
        self.db.add(scenario)
        self.db.flush()
        identifier = scenario.id
        self.db.add(m.ScenarioDocument(scenario_id=identifier, filename="notes.md", text="Secret",
                                      revision="a" * 64, index_json={"scenes": [], "passages": []}))
        self.db.add(m.SessionScenario(session_id=self.session_id, scenario_id=identifier, version=5))
        self.db.commit()
        self.db.execute(delete(m.Scenario).where(m.Scenario.id == identifier))
        self.db.commit()
        self.db.expire_all()
        self.assertEqual(self.db.scalars(select(m.ScenarioDocument)).all(), [])
        state = self.db.get(m.SessionScenario, self.session_id)
        self.assertIsNone(state.scenario_id)
        self.assertEqual(state.version, 5)
        self.db.execute(delete(m.Session).where(m.Session.id == self.session_id))
        self.db.commit()
        self.assertEqual(self.db.scalars(select(m.SessionScenario)).all(), [])

    def test_alembic_upgrade_and_downgrade_match_models(self):
        engine = create_engine("sqlite://")
        path = Path(__file__).resolve().parents[1] / "apps/api/migrations/versions/84ce5237dbbb_scenario_and_whispers.py"
        spec = importlib.util.spec_from_file_location("scenario_migration", path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        with engine.begin() as connection:
            m.Base.metadata.create_all(connection, tables=[t for t in m.Base.metadata.sorted_tables if t.name not in TABLES])
            migration.op = Operations(MigrationContext.configure(connection))
            migration.upgrade()
            for name in TABLES:
                columns = {c["name"]: c for c in inspect(connection).get_columns(name)}
                model = m.Base.metadata.tables[name]
                self.assertEqual(set(columns), set(model.columns.keys()))
                for column in model.columns:
                    self.assertEqual(columns[column.name]["nullable"], column.nullable, (name, column.name))
            migration.downgrade()
            self.assertTrue(TABLES.isdisjoint(inspect(connection).get_table_names()))
        engine.dispose()


if __name__ == "__main__":
    unittest.main()
