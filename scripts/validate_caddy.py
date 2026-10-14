#!/usr/bin/env python3
"""Validate real Caddy syntax/certificates using existing private deployment bundles."""
import argparse
import os
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def validate(caddy, root):
    for stack, filename in [("vm", "Caddyfile"), ("vm", "Caddyfile.demo"), ("gpu", "Caddyfile")]:
        folder = root / "deploy" / stack
        env = {**os.environ}
        for line in (folder / ".env").read_text().splitlines():
            if line and not line.startswith("#"):
                key, value = line.split("=", 1)
                env[key] = value
        env["PUBLIC_WSS_ORIGIN"] = f"wss://{env.get('PUBLIC_DOMAIN', 'localhost')}:{env.get('PUBLIC_HTTPS_PORT', '443')}"
        with tempfile.TemporaryDirectory(prefix="dungeonbot-caddy-verify-") as temporary:
            files = []
            for name in [filename] + (["routes.caddy"] if stack == "vm" else []):
                source = (ROOT / "deploy" / stack / name).read_text()
                source = source.replace("/etc/dungeonbot/routes.caddy", str(Path(temporary) / "routes.caddy"))
                for role in ("vm", "gpu"):
                    for suffix in ("cert", "key"):
                        path = folder / ".runtime/secrets" / (role + (".pem" if suffix == "cert" else ".key"))
                        source = source.replace("/run/secrets/" + role + "_" + suffix, str(path))
                output = Path(temporary) / name
                output.write_text(source)
                files.append(output)
            result = subprocess.run([caddy, "validate", "--config", str(files[0]), "--adapter", "caddyfile"], env=env, capture_output=True, text=True)
            if result.returncode:
                print(result.stderr)
                raise SystemExit("Caddy rejected " + stack + "/" + filename)
    print("Public/private Caddy configurations and leaf certificates validated")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--caddy", default="caddy")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    validate(args.caddy, args.root.resolve())
