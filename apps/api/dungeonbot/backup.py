"""Authenticated streaming backup container and fresh-target restore helpers."""
import base64
import json
import os
import struct
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy.engine import make_url

MAGIC = b"DBBK\x01"
CHUNK_SIZE = 65536
FRAME = struct.Struct("!QB12sI")


def backup_key(path):
    path = Path(path)
    if path.stat().st_mode & 0o077:
        raise ValueError("Backup key must be private (0600)")
    key = base64.urlsafe_b64decode(path.read_bytes().strip())
    if len(key) != 32:
        raise ValueError("Backup key must contain 32 random bytes")
    return key


def generate_key(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(base64.urlsafe_b64encode(os.urandom(32)) + b"\n")
        file.flush()
        os.fsync(file.fileno())


def encrypt_backup(source, target, key, metadata):
    cipher, header = AESGCM(key), MAGIC + os.urandom(16)
    target.write(header)
    sequence = 0

    def frame(flag, plaintext):
        nonlocal sequence
        nonce = os.urandom(12)
        aad = header + struct.pack("!QB", sequence, flag)
        encrypted = cipher.encrypt(nonce, plaintext, aad)
        target.write(FRAME.pack(sequence, flag, nonce, len(encrypted)))
        target.write(encrypted)
        sequence += 1

    encoded = json.dumps(metadata, ensure_ascii=False).encode()
    if len(encoded) > 8192:
        raise ValueError("Backup metadata too large")
    frame(2, encoded)
    while chunk := source.read(CHUNK_SIZE):
        frame(0, chunk)
    frame(1, b"")  # Authenticated EOF prevents undetected truncation.


def exact(source, size):
    result = source.read(size)
    if len(result) != size:
        raise ValueError("Truncated backup")
    return result


def decrypt_backup(source, target, key):
    header = exact(source, len(MAGIC) + 16)
    if not header.startswith(MAGIC):
        raise ValueError("Unsupported backup container")
    cipher, sequence, metadata = AESGCM(key), 0, None
    while True:
        number, flag, nonce, length = FRAME.unpack(exact(source, FRAME.size))
        if number != sequence or flag not in {0, 1, 2} or not 16 <= length <= CHUNK_SIZE + 16:
            raise ValueError("Invalid backup frame")
        plaintext = cipher.decrypt(nonce, exact(source, length), header + struct.pack("!QB", number, flag))
        if sequence == 0:
            if flag != 2 or len(plaintext) > 8192:
                raise ValueError("Missing backup metadata")
            metadata = json.loads(plaintext)
            if metadata.get("schema_version") != 1 or metadata.get("database_kind") not in {"postgresql", "sqlite"}:
                raise ValueError("Unsupported backup metadata")
        elif flag == 0:
            target.write(plaintext)
        elif flag == 1:
            if plaintext or source.read(1):
                raise ValueError("Invalid backup terminator")
            return metadata
        else:
            raise ValueError("Unexpected metadata frame")
        sequence += 1


@contextmanager
def postgres_environment(database_url):
    url = make_url(database_url)
    if url.get_backend_name() != "postgresql":
        raise ValueError("PostgreSQL URL required")
    env = {name: value for name, value in os.environ.items() if name in {"PATH", "LD_LIBRARY_PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR"}}
    env.update(PGHOST=url.host or "localhost", PGPORT=str(url.port or 5432), PGUSER=url.username or "dungeonbot", PGDATABASE=url.database or "dungeonbot", PGCONNECT_TIMEOUT="10", PGAPPNAME="dungeonbot-backup")
    env["PGSSLMODE"] = str(url.query.get("sslmode", url.query.get("ssl", "prefer")))
    for field in ("sslrootcert", "sslcert", "sslkey"):
        if field in url.query:
            env["PG" + field.upper()] = str(url.query[field])
    with tempfile.TemporaryDirectory(prefix="dungeonbot-pgpass-") as temporary:
        if url.password:
            fields = [env["PGHOST"], env["PGPORT"], env["PGDATABASE"], env["PGUSER"], url.password]
            if any(any(character in field for character in ("\n", "\r", "\0")) for field in fields):
                raise ValueError("PostgreSQL passfile fields contain unsupported control characters")
            password_file = Path(temporary) / "pgpass"
            with password_file.open("x") as file:
                password_file.chmod(0o600)
                file.write(":".join(field.replace("\\", "\\\\").replace(":", "\\:") for field in fields) + "\n")
            env["PGPASSFILE"] = str(password_file)
        yield env


def pg_dump_to_container(database_url, output, key, metadata):
    with tempfile.TemporaryFile() as errors, postgres_environment(database_url) as env:
        process = subprocess.Popen(["pg_dump", "--format=custom", "--no-owner", "--no-privileges"], env=env, stdout=subprocess.PIPE, stderr=errors)
        assert process.stdout is not None
        try:
            encrypt_backup(process.stdout, output, key, metadata)
            if process.wait() != 0:
                raise RuntimeError("PostgreSQL backup failed; check client/server versions and access")
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
            process.stdout.close()


def pg_restore_file(database_url, source):
    with tempfile.TemporaryFile() as errors, postgres_environment(database_url) as env:
        result = subprocess.run(["pg_restore", "--no-owner", "--no-privileges", "--exit-on-error", "--single-transaction", "--dbname", env["PGDATABASE"], str(source)], env=env, stdout=subprocess.DEVNULL, stderr=errors, check=False)
        if result.returncode:
            raise RuntimeError("PostgreSQL restore failed; target remains closed")


def backup_metadata(kind, journal, count, revision):
    return {
        "schema_version": 1, "database_kind": kind,
        "created_at": datetime.now(UTC).isoformat(), "alembic_revision": revision,
        "journal_id": journal.identity(), "journal_min_records": count,
    }
