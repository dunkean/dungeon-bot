import asyncio
import io
import json
import os
import shutil
import sys
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import asyncpg
import httpx
import pytest
from conftest import Browser, FakeGPU
from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet
from dungeonbot import models as m
from dungeonbot.backup import FRAME, MAGIC, decrypt_backup, encrypt_backup, generate_key, postgres_environment
from dungeonbot.config import Settings
from dungeonbot.db import Database
from dungeonbot.erasure_journal import ErasureJournal
from dungeonbot.main import create_app
from dungeonbot.privacy import erase_person
from dungeonbot.restore_privacy import apply_journal
from dungeonbot.security import digest, password_hasher
from sqlalchemy import func, select
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]


def test_backup_container_authenticated_streaming_and_truncation():
    key = os.urandom(32)
    plaintext = b"private fixture transcript\0" * 8000
    metadata = {"schema_version": 1, "database_kind": "sqlite", "journal_id": str(uuid4()), "journal_min_records": 0}
    encrypted = io.BytesIO()
    encrypt_backup(io.BytesIO(plaintext), encrypted, key, metadata)
    ciphertext = encrypted.getvalue()
    assert b"private fixture transcript" not in ciphertext
    output = io.BytesIO()
    assert decrypt_backup(io.BytesIO(ciphertext), output, key) == metadata
    assert output.getvalue() == plaintext
    for length in [0, 5, 60, len(ciphertext) - 1, len(ciphertext) - 40]:
        with pytest.raises((ValueError, InvalidTag)):
            decrypt_backup(io.BytesIO(ciphertext[:length]), io.BytesIO(), key)
    modified = bytearray(ciphertext)
    modified[100] ^= 1
    with pytest.raises(InvalidTag):
        decrypt_backup(io.BytesIO(modified), io.BytesIO(), key)
    with pytest.raises(InvalidTag):
        decrypt_backup(io.BytesIO(ciphertext), io.BytesIO(), os.urandom(32))
    with pytest.raises(ValueError):
        decrypt_backup(io.BytesIO(ciphertext + b"unexpected tail"), io.BytesIO(), key)
    offset, frames = len(MAGIC) + 16, []
    while offset < len(ciphertext):
        _, _, _, length = FRAME.unpack(ciphertext[offset:offset + FRAME.size])
        frames.append(ciphertext[offset:offset + FRAME.size + length])
        offset += FRAME.size + length
    frames[1], frames[2] = frames[2], frames[1]
    with pytest.raises(ValueError):
        decrypt_backup(io.BytesIO(ciphertext[:len(MAGIC) + 16] + b"".join(frames)), io.BytesIO(), key)


def test_postgres_child_uses_private_passfile_without_application_secrets(monkeypatch):
    monkeypatch.setenv("SERVICE_SECRET", "synthetic-secret-sentinel")
    monkeypatch.setenv("DATABASE_URL", "synthetic-secret-sentinel")
    with postgres_environment("postgresql+asyncpg://backup_user:p%3Aq%5Cr@127.0.0.1/test_backup") as env:
        assert not {"PGPASSWORD", "DATABASE_URL", "SERVICE_SECRET"}.intersection(env)
        path = Path(env["PGPASSFILE"])
        assert path.stat().st_mode & 0o077 == 0
        assert path.read_text().endswith("p\\:q\\\\r\n")
    assert not path.exists()


async def test_write_ahead_erasure_intent_survives_database_rollback(app):
    async with app.state.db.sessions() as db:
        user = m.User(email="rollback@example.org", password_hash="test-fixture")
        db.add(user)
        await db.flush()
        person = m.Person(user_id=user.id, display_name="Rollback fixture")
        db.add(person)
        await db.commit()
        person_id, user_id = person.id, user.id
        await erase_person(db, person_id, user_id)
        await db.rollback()
    journal = ErasureJournal(app.state.config.erasure_journal_dir, app.state.config.voice_encryption_key)
    raw_files = b"".join(path.read_bytes() for path in journal.directory.glob("*.fernet"))
    assert person_id.encode() not in raw_files and b"Rollback fixture" not in raw_files
    async with app.state.db.sessions() as db:
        assert await db.get(m.Person, person_id)
        assert (await apply_journal(db, journal))["person"] == 1
        await db.commit()
        assert await db.get(m.Person, person_id) is None
        assert await db.get(m.User, user_id) is None


async def test_old_consent_erasure_does_not_revoke_a_new_consent_generation(app):
    async with app.state.db.sessions() as db:
        person = m.Person(display_name="Consent generation fixture")
        db.add(person)
        await db.flush()
        old = m.Consent(person_id=person.id, scope="voiceprint", legal_text_hash="a" * 64)
        new = m.Consent(person_id=person.id, scope="voiceprint", legal_text_hash="b" * 64)
        db.add_all([old, new])
        await db.flush()
        encryption = Fernet(app.state.config.voice_encryption_key.encode())
        expired = m.VoiceProfile(person_id=person.id, consent_id=old.id, model_id="old-fixture", embedding_ciphertext=encryption.encrypt(b"[[1,0]]"))
        current = m.VoiceProfile(person_id=person.id, consent_id=new.id, model_id="new-fixture", embedding_ciphertext=encryption.encrypt(b"[[0,1]]"))
        db.add_all([expired, current])
        await db.commit()
        old_id, new_id = old.id, current.id
    journal = ErasureJournal(app.state.config.erasure_journal_dir, app.state.config.voice_encryption_key)
    journal.write("consent", digest(old_id))
    async with app.state.db.sessions() as db:
        assert (await apply_journal(db, journal))["consent"] == 1
        await db.commit()
        rows = list((await db.scalars(select(m.VoiceProfile))).all())
        assert [row.id for row in rows] == [new_id]


async def test_backup_pruning_only_removes_old_encrypted_archives(tmp_path):
    old, recent, key = tmp_path / "old.dbbak", tmp_path / "recent.dbbak", tmp_path / "backup.key"
    for path in (old, recent, key):
        path.write_bytes(b"synthetic fixture")
    import time
    age = time.time() - 40 * 86400
    os.utime(old, (age, age))
    os.utime(key, (age, age))
    dry = await command(["scripts/database_backup.py", "prune", "--directory", str(tmp_path)], os.environ.copy())
    assert dry[0] == 0 and json.loads(dry[1])["eligible_backups"] == 1 and old.exists()
    done = await command(["scripts/database_backup.py", "prune", "--directory", str(tmp_path), "--execute"], os.environ.copy())
    assert done[0] == 0 and not old.exists() and recent.exists() and key.exists()


async def command(args, env):
    process = await asyncio.create_subprocess_exec(sys.executable, *args, cwd=ROOT, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stdout, stderr = await asyncio.wait_for(process.communicate(), 60)
    return process.returncode, stdout.decode(), stderr.decode()


@pytest.mark.parametrize("kind", ["sqlite", "postgresql"])
async def test_encrypted_backup_restore_applies_newer_erasure_and_closes_old_access(tmp_path, kind):
    postgres_url = os.environ.get("TEST_DATABASE_URL")
    if kind == "postgresql" and (not postgres_url or not shutil.which("pg_dump")):
        pytest.skip("Actual PostgreSQL URL and matching client tools required")
    voice_key = Fernet.generate_key().decode()
    source_name, target_name = "backup_source_" + uuid4().hex, "backup_target_" + uuid4().hex
    administrator = None
    if kind == "postgresql":
        parsed = make_url(postgres_url)
        administrator = await asyncpg.connect(parsed.set(drivername="postgresql").render_as_string(hide_password=False))
        await administrator.execute(f'CREATE DATABASE "{source_name}"')
        await administrator.execute(f'CREATE DATABASE "{target_name}"')
        source_url = parsed.set(database=source_name).render_as_string(hide_password=False)
        target_url = parsed.set(database=target_name).render_as_string(hide_password=False)
    else:
        source_url = f"sqlite+aiosqlite:///{tmp_path / 'source.sqlite'}"
        target_url = f"sqlite+aiosqlite:///{tmp_path / 'restored.sqlite'}"
    source_journal = tmp_path / "source-journal"
    restored_journal = tmp_path / "restored-journal"
    env = {**os.environ, "APP_MODE": "test", "DATABASE_URL": source_url, "RESTORE_DATABASE_URL": target_url,
           "VOICE_ENCRYPTION_KEY": voice_key, "ERASURE_JOURNAL_DIR": str(source_journal),
           "PYTHONPATH": "apps/api:packages/contracts"}
    config = Settings(app_mode="test", database_url=source_url, voice_encryption_key=voice_key, erasure_journal_dir=str(source_journal), cookie_secure=False, public_origin="http://test")
    db = Database(config)
    try:
        migrated = await command(["-m", "alembic", "-c", "apps/api/alembic.ini", "upgrade", "head"], env)
        assert migrated[0] == 0
        async with db.sessions() as session:
            deleted_user = m.User(email="deleted-backup@example.org", password_hash="test-fixture", is_admin=True)
            survivor = m.User(email="survivor-backup@example.org", password_hash=await asyncio.to_thread(password_hasher.hash, "Backup-passphrase-123"))
            session.add_all([deleted_user, survivor])
            await session.flush()
            deleted_person = m.Person(user_id=deleted_user.id, display_name="Erased backup subject")
            survivor_person = m.Person(user_id=survivor.id, display_name="Survivor fixture")
            campaign = m.Campaign(owner_user_id=deleted_user.id, name="Preserved campaign")
            session.add_all([deleted_person, survivor_person, campaign])
            await session.flush()
            party = m.Session(campaign_id=campaign.id, title="Backup fixture", status="LIVE", started_at=m.now())
            session.add(party)
            await session.flush()
            participant = m.SessionParticipant(session_id=party.id, person_id=deleted_person.id, role="owner")
            session.add(participant)
            await session.flush()
            device = m.CaptureDevice(session_id=party.id, owner_participant_id=participant.id, name="Erased microphone", status="CONNECTED")
            session.add(device)
            await session.flush()
            session.add(m.CaptureDevicePerson(device_id=device.id, participant_id=participant.id))
            private = m.Utterance(session_id=party.id, person_id=deleted_person.id, start_ms=0, end_ms=1000, text="Private words removed", raw_text="Private words removed")
            preserved = m.Utterance(session_id=party.id, person_id=survivor_person.id, start_ms=1000, end_ms=2000, text="Preserved fixture words", raw_text="Preserved fixture words")
            session.add_all([private, preserved])
            await session.flush()
            session.add(m.UtteranceSource(utterance_id=private.id, stream_id=device.id, source_start_sample=0, source_end_sample=16000))
            session.add(m.CampaignMembership(campaign_id=campaign.id, user_id=deleted_user.id, role="owner"))
            session.add(m.AuthSession(token_hash="a" * 64, csrf_hash="b" * 64, person_id=deleted_person.id, user_id=deleted_user.id, expires_at=m.now() + timedelta(days=7)))
            session.add(m.Invitation(session_id=party.id, token_hash="c" * 64, expires_at=m.now() + timedelta(days=7)))
            consent = m.Consent(person_id=deleted_person.id, scope="voiceprint", legal_text_hash="d" * 64)
            session.add(consent)
            await session.flush()
            profile = m.VoiceProfile(person_id=deleted_person.id, consent_id=consent.id, model_id="backup-fixture", embedding_ciphertext=Fernet(voice_key.encode()).encrypt(b"[[1,0]]"))
            session.add(profile)
            await session.flush()
            session.add(m.VoiceSample(profile_id=profile.id, duration_ms=1000, audio_ciphertext=Fernet(voice_key.encode()).encrypt(b"synthetic reference fixture"), retention_until=m.now() + timedelta(days=7)))
            await session.commit()
            deleted_id, user_id, campaign_id, party_id = deleted_person.id, deleted_user.id, campaign.id, party.id
        key_file, archive = tmp_path / "backup.key", tmp_path / "snapshot.dbbak"
        generate_key(key_file)
        created = await command(["scripts/database_backup.py", "backup", "--key-file", str(key_file), "--output", str(archive)], env)
        assert created[0] == 0, created[2]
        assert archive.stat().st_mode & 0o077 == 0
        assert b"Private words removed" not in archive.read_bytes()
        # Erasure occurs AFTER the encrypted backup, after transferring ownership.
        async with db.sessions() as session:
            (await session.get(m.Campaign, campaign_id)).owner_user_id = survivor.id
            await session.flush()
            await erase_person(session, deleted_id, user_id)
            await session.commit()
        journal = ErasureJournal(source_journal, voice_key)
        before_restore = journal.records()
        restored = await command(["scripts/database_backup.py", "restore", "--key-file", str(key_file), "--backup", str(archive), "--latest-erasure-journal", str(source_journal), "--target-erasure-journal", str(restored_journal), "--offline-restore"], env)
        assert restored[0] == 0, restored[2]
        assert json.loads(restored[1])["access"] == "closed_until_memberships_are_reassigned"
        assert journal.records() == before_restore  # Restore never mutates the live source journal.
        target_config = config.model_copy(update={"database_url": target_url, "erasure_journal_dir": str(restored_journal)})
        target = Database(target_config)
        try:
            async with target.sessions() as session:
                assert await session.get(m.Person, deleted_id) is None
                old_user = await session.get(m.User, user_id)
                assert old_user and not old_user.is_active and "deleted-backup" not in old_user.email
                assert await session.scalar(select(func.count()).select_from(m.AuthSession)) == 0
                assert await session.scalar(select(func.count()).select_from(m.CampaignMembership)) == 0
                assert await session.scalar(select(func.count()).select_from(m.VoiceProfile)) == 0
                assert await session.scalar(select(func.count()).select_from(m.VoiceSample)) == 0
                assert (await session.get(m.Session, party_id)).status == "ENDED"
                assert [row.text for row in (await session.scalars(select(m.Utterance))).all()] == ["Preserved fixture words"]
                assert (await session.scalar(select(m.Invitation))).revoked_at
                assert await session.scalar(select(func.count()).select_from(m.ErasureTombstone).where(m.ErasureTombstone.kind == "sealed_session")) == 1
            app = create_app(target_config, FakeGPU())
            async with Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                assert (await client.post("/api/v1/auth/login", json={"email": "survivor-backup@example.org", "password": "Backup-passphrase-123"})).status_code == 200
                assert (await client.get(f"/api/v1/campaigns/{campaign_id}")).status_code == 404
            recovered = await command(["scripts/manage.py", "recover-campaign-owner", "--email", "survivor-backup@example.org", "--campaign-id", campaign_id], {**env, "DATABASE_URL": target_url, "ERASURE_JOURNAL_DIR": str(restored_journal)})
            assert recovered[0] == 0
            async with target.sessions() as session:
                assert (await session.scalar(select(m.CampaignMembership))).user_id == survivor.id
            await app.state.db.engine.dispose()
        finally:
            await target.engine.dispose()
        async with db.sessions() as session:
            assert (await session.get(m.Session, party_id)).status == "LIVE"
    finally:
        await db.engine.dispose()
        if administrator:
            await administrator.execute(f'DROP DATABASE "{target_name}" WITH (FORCE)')
            await administrator.execute(f'DROP DATABASE "{source_name}" WITH (FORCE)')
            await administrator.close()
