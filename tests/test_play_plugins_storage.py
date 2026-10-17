import importlib.util
import unittest
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from dungeonbot import models as m
from sqlalchemy import create_engine, delete, inspect, select, text
from sqlalchemy.orm import Session

TABLES = {"character_sheets", "initiatives", "initiative_entries"}


class PlayStorageTests(unittest.TestCase):
    def test_migration_columns_nullability_and_rollback(self):
        engine = create_engine("sqlite://")
        path = Path(__file__).resolve().parents[1] / "apps/api/migrations/versions/95df6348eccc_sheets_and_initiative.py"
        spec = importlib.util.spec_from_file_location("play_migration", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with engine.begin() as connection:
            m.Base.metadata.create_all(connection, tables=[t for t in m.Base.metadata.sorted_tables if t.name not in TABLES])
            module.op = Operations(MigrationContext.configure(connection))
            module.upgrade()
            for name in TABLES:
                columns = {c["name"]: c for c in inspect(connection).get_columns(name)}
                expected = m.Base.metadata.tables[name]
                self.assertEqual(set(columns), set(expected.columns.keys()))
                for column in expected.columns:
                    self.assertEqual(columns[column.name]["nullable"], column.nullable)
            module.downgrade()
            self.assertTrue(TABLES.isdisjoint(inspect(connection).get_table_names()))
        engine.dispose()

    def test_character_and_session_foreign_key_cleanup(self):
        engine = create_engine("sqlite://")
        with engine.begin() as connection:
            connection.execute(text("PRAGMA foreign_keys=ON"))
            m.Base.metadata.create_all(connection)
        with Session(engine) as db:
            user = m.User(email="test@example.org", password_hash="unused")
            db.add(user)
            db.flush()
            campaign = m.Campaign(owner_user_id=user.id, name="Test")
            db.add(campaign)
            db.flush()
            session = m.Session(campaign_id=campaign.id, title="Test")
            char = m.Character(campaign_id=campaign.id, name="Test")
            db.add_all([session, char])
            db.flush()
            db.add(m.CharacterSheet(character_id=char.id, data_json={"name": "Test", "format": "fightclub5"}))
            db.add(m.Initiative(session_id=session.id))
            db.add(m.InitiativeEntry(session_id=session.id, character_id=char.id, name="Test", initiative=14))
            db.commit()
            session_id, character_id = session.id, char.id
            db.execute(delete(m.Character).where(m.Character.id == character_id))
            db.commit()
            db.expire_all()
            self.assertEqual(db.scalars(select(m.CharacterSheet)).all(), [])
            self.assertIsNone(db.scalar(select(m.InitiativeEntry)).character_id)
            db.execute(delete(m.Session).where(m.Session.id == session_id))
            db.commit()
            self.assertEqual(db.scalars(select(m.InitiativeEntry)).all(), [])
            self.assertEqual(db.scalars(select(m.Initiative)).all(), [])
        engine.dispose()


if __name__ == "__main__":
    unittest.main()
