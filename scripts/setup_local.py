#!/usr/bin/env python3
"""Generate local-only demo configuration with fresh secrets. Existing files are preserved."""

import argparse
import pathlib
import secrets

from cryptography.fernet import Fernet

parser = argparse.ArgumentParser()
parser.add_argument("--mode", choices=["demo"], required=True)
args = parser.parse_args()
root = pathlib.Path(__file__).resolve().parents[1]
(root / "data").mkdir(exist_ok=True, mode=0o700)
if not (root / ".env").exists():
    shared = secrets.token_urlsafe(48)
    key = Fernet.generate_key().decode()
    (root / ".env").write_text(
        f"APP_MODE=demo\nDATABASE_URL=sqlite+aiosqlite:///./data/local.db\nPUBLIC_ORIGIN=http://localhost:5173\nCOOKIE_SECURE=false\nSERVICE_SECRET={shared}\nVOICE_ENCRYPTION_KEY={key}\nGPU_URL=http://127.0.0.1:8091\nGPU_PRIVATE_TRANSPORT=loopback\n"
    )
    (root / ".env").chmod(0o600)
    if not (root / ".env.gpu").exists():
        (root / ".env.gpu").write_text(
            f"APP_MODE=demo\nSERVICE_SECRET={shared}\nWORKER_EVENT_KEY={Fernet.generate_key().decode()}\nVM_URL=http://127.0.0.1:8090\nVM_PRIVATE_TRANSPORT=loopback\nASR_BACKEND=mock\nDIAR_BACKEND=mock\nEMBEDDING_BACKEND=mock\nLLM_PROVIDER=disabled\nEVENT_SPOOL_DIR=data/worker-events\n"
        )
        (root / ".env.gpu").chmod(0o600)
    print("Configuration locale créée. DÉMO : aucune reconnaissance de parole réelle.")
else:
    print("Configuration existante conservée.")
