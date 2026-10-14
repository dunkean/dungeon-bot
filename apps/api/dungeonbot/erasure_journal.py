"""Encrypted write-ahead erasure intents, kept separately from DB snapshots."""
import json
import os
from pathlib import Path
from uuid import uuid4

from cryptography.fernet import Fernet
from pydantic import BaseModel, ConfigDict, Field

KINDS = {"person", "session", "stream", "utterance", "profile", "consent", "sample", "audio", "sealed_session"}


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str
    target_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


class ErasureJournal:
    def __init__(self, directory, voice_key):
        self.directory = Path(directory)
        self.cipher = Fernet(voice_key.encode())

    def atomic_write(self, path, body, *, exclusive=False):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp = self.directory / (uuid4().hex + ".tmp")
        try:
            with temp.open("xb") as file:
                temp.chmod(0o600)
                file.write(self.cipher.encrypt(body))
                file.flush()
                os.fsync(file.fileno())
            if exclusive:
                try:
                    os.link(temp, path)
                except FileExistsError:
                    pass
            else:
                temp.replace(path)
            fd = os.open(self.directory, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            temp.unlink(missing_ok=True)

    def identity(self, create=False):
        path = self.directory / "identity.fernet"
        if not path.exists():
            if not create:
                raise ValueError("Latest erasure journal is required")
            self.atomic_write(path, json.dumps({"schema_version": 1, "journal_id": str(uuid4())}).encode(), exclusive=True)
        data = json.loads(self.cipher.decrypt(path.read_bytes()))
        if data.get("schema_version") != 1:
            raise ValueError("Unsupported erasure journal version")
        from uuid import UUID
        return str(UUID(data["journal_id"]))

    def write(self, kind, target_hash):
        if kind not in KINDS:
            raise ValueError("Unknown erasure scope")
        record = Record(kind=kind, target_hash=target_hash)
        self.identity(create=True)
        path = self.directory / f"{kind}.{target_hash}.fernet"
        if not path.exists():
            self.atomic_write(path, record.model_dump_json().encode())
        else:
            existing = Record.model_validate_json(self.cipher.decrypt(path.read_bytes()))
            if existing != record:
                raise ValueError("Erasure journal identity mismatch")

    def records(self):
        self.identity()
        records = set()
        for path in sorted(self.directory.glob("*.fernet")):
            if path.name == "identity.fernet":
                continue
            record = Record.model_validate_json(self.cipher.decrypt(path.read_bytes()))
            if record.kind not in KINDS or path.name != f"{record.kind}.{record.target_hash}.fernet":
                raise ValueError("Invalid erasure journal record")
            records.add((record.kind, record.target_hash))
        return records
