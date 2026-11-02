#!/usr/bin/env python3
"""Local encrypted backup/restore. Restores only to a new/empty target."""
import argparse
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / path) for path in ("apps/api", "packages/contracts", "packages/knowledge")]

from dungeonbot.backup import (  # noqa: E402
    backup_key,
    backup_metadata,
    decrypt_backup,
    encrypt_backup,
    generate_key,
    pg_dump_to_container,
    pg_restore_file,
)
from dungeonbot.config import Settings  # noqa: E402
from dungeonbot.db import Database  # noqa: E402
from dungeonbot.erasure_journal import ErasureJournal  # noqa: E402
from dungeonbot.restore_privacy import (  # noqa: E402
    apply_journal,
    seal_restored_database,
    synchronize_journal,
)
from dungeonbot.retention import purge_expired  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402


async def backup(args, config):
    destination = args.output.resolve()
    if destination.exists():
        raise ValueError("Backup output already exists")
    key = backup_key(args.key_file)
    journal = ErasureJournal(config.erasure_journal_dir, config.voice_encryption_key)
    db = Database(config)
    try:
        async with db.sessions() as session:
            await synchronize_journal(session, journal)
            await apply_journal(session, journal)
            await session.commit()
            revision = await session.scalar(text("SELECT version_num FROM alembic_version"))
        kind = make_url(config.database_url).get_backend_name()
        metadata = backup_metadata(kind, journal, len(journal.records()), revision)
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, pending = tempfile.mkstemp(prefix=".backup-", dir=destination.parent)
        try:
            with os.fdopen(fd, "wb") as output:
                if kind == "postgresql":
                    pg_dump_to_container(config.database_url, output, key, metadata)
                elif kind == "sqlite":
                    with tempfile.TemporaryDirectory() as temporary:
                        snapshot = Path(temporary) / "snapshot.sqlite"
                        source = sqlite3.connect(make_url(config.database_url).database)
                        target = sqlite3.connect(snapshot)
                        try:
                            source.backup(target)
                        finally:
                            target.close()
                            source.close()
                        with snapshot.open("rb") as input_file:
                            encrypt_backup(input_file, output, key, metadata)
                else:
                    raise ValueError("Unsupported database")
                output.flush()
                os.fsync(output.fileno())
            # Atomic publish without overwriting an existing backup.
            os.link(pending, destination)
            directory_fd = os.open(destination.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            Path(pending).unlink(missing_ok=True)
        print(json.dumps({"backup": str(destination), "encrypted": True, "database_kind": kind, "journal_records": metadata["journal_min_records"]}))
    finally:
        await db.engine.dispose()


async def restore(args, config):
    if not args.offline_restore:
        raise ValueError("Stop public services and use --offline-restore")
    target_url = os.environ.get("RESTORE_DATABASE_URL")
    if not target_url or target_url == config.database_url:
        raise ValueError("RESTORE_DATABASE_URL must specify a separate empty database")
    journal = ErasureJournal(args.latest_erasure_journal, config.voice_encryption_key)
    journal_id, records = journal.identity(), journal.records()
    with tempfile.TemporaryDirectory(prefix="dungeonbot-restore-") as temporary:
        dump = Path(temporary) / "verified.dump"
        with args.backup.open("rb") as source, dump.open("xb") as output:
            dump.chmod(0o600)
            metadata = decrypt_backup(source, output, backup_key(args.key_file))
        if metadata["journal_id"] != journal_id or len(records) < metadata["journal_min_records"]:
            raise ValueError("Wrong or older erasure journal; restore refused")
        target = make_url(target_url)
        if target.get_backend_name() != metadata["database_kind"]:
            raise ValueError("Backup and target database types differ")
        journal_destination = args.target_erasure_journal.resolve()
        if journal_destination == args.latest_erasure_journal.resolve() or (journal_destination.exists() and any(journal_destination.iterdir())):
            raise ValueError("Target erasure journal must be a separate empty directory")
        target_config = config.model_copy(update={"database_url": target_url, "erasure_journal_dir": str(journal_destination)})
        if metadata["database_kind"] == "sqlite":
            destination = Path(target.database).resolve()
            if destination.exists():
                raise ValueError("SQLite restore target already exists")
            destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.link(dump, destination) if dump.stat().st_dev == destination.parent.stat().st_dev else copy_private(dump, destination)
        else:
            probe = Database(target_config)
            try:
                async with probe.sessions() as session:
                    nonempty = await session.scalar(text("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'"))
                    if nonempty:
                        raise ValueError("PostgreSQL restore target is not empty")
            finally:
                await probe.engine.dispose()
            pg_restore_file(target_url, dump)
        journal_destination.mkdir(parents=True, exist_ok=True, mode=0o700)
        for file in sorted(args.latest_erasure_journal.glob("*.fernet")):
            copy_private(file, journal_destination / file.name)
        restored_journal = ErasureJournal(journal_destination, config.voice_encryption_key)
        # Migrate a historical snapshot before applying current erasure logic.
        env = os.environ.copy()
        env.update(DATABASE_URL=target_url, APP_MODE="test", PYTHONPATH=os.pathsep.join(str(ROOT / path) for path in ("apps/api", "packages/contracts", "packages/knowledge")))
        migrated = subprocess.run([sys.executable, "-m", "alembic", "-c", str(ROOT / "apps/api/alembic.ini"), "upgrade", "head"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if migrated.returncode:
            raise RuntimeError("Restore migration failed; target remains closed")
        db = Database(target_config)
        try:
            async with db.sessions() as session:
                counts = await apply_journal(session, restored_journal)
                await purge_expired(session, config.guest_ttl_hours)
                await seal_restored_database(session)
                await session.commit()
        finally:
            await db.engine.dispose()
        print(json.dumps({"restored": True, "erasure_counts": counts, "access": "closed_until_memberships_are_reassigned", "sessions": "sealed"}))


def copy_private(source, target):
    import shutil
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as output, source.open("rb") as input_file:
        shutil.copyfileobj(input_file, output, length=65536)
        output.flush()
        os.fsync(output.fileno())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    keygen = sub.add_parser("keygen")
    keygen.add_argument("--key-file", type=Path, required=True)
    create = sub.add_parser("backup")
    create.add_argument("--key-file", type=Path, required=True)
    create.add_argument("--output", type=Path, required=True)
    recover = sub.add_parser("restore")
    recover.add_argument("--key-file", type=Path, required=True)
    recover.add_argument("--backup", type=Path, required=True)
    recover.add_argument("--latest-erasure-journal", type=Path, required=True)
    recover.add_argument("--target-erasure-journal", type=Path, required=True)
    recover.add_argument("--offline-restore", action="store_true")
    prune = sub.add_parser("prune")
    prune.add_argument("--directory", type=Path, required=True)
    prune.add_argument("--older-than-days", type=int, default=30)
    prune.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    try:
        if args.action == "keygen":
            generate_key(args.key_file)
            print("Backup key created (0600); keep separately from snapshots")
        elif args.action == "prune":
            if not 1 <= args.older_than_days <= 3650:
                raise ValueError("Backup retention must be between 1 and 3650 days")
            import time
            threshold = time.time() - args.older_than_days * 86400
            paths = [path for path in args.directory.glob("*.dbbak") if path.is_file() and not path.is_symlink() and path.stat().st_mtime < threshold]
            if args.execute:
                for path in paths:
                    path.unlink()
            print(json.dumps({"eligible_backups": len(paths), "deleted": len(paths) if args.execute else 0, "retention_days": args.older_than_days}))
        else:
            asyncio.run((backup if args.action == "backup" else restore)(args, Settings()))
    except Exception as error:
        # SQL/URL/crypto exception reprs can expose credentials or personal data.
        print(f"Backup operation failed: {type(error).__name__}; services must remain closed after a failed restore", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
