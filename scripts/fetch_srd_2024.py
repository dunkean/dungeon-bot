"""Import or verify the pinned 2024 database without executing upstream code.

--offline verifies vendored bytes and regenerates the catalog manifest. Neither
mode starts a service or loads any models. Official PDF excerpts are curated
files tracked with this importer, not a claim of complete PDF coverage.
"""
import argparse
import hashlib
import json
from pathlib import Path
from urllib.request import Request, urlopen

REVISION = "97fb4736205be88b7ba73128c0822e5d1a80642e"
DESTINATION = Path(__file__).resolve().parents[1] / "knowledge/systems/dnd5e-srd-2024"


def verify_content(entry, raw):
    records = json.loads(raw)
    if not isinstance(records, list) or len(records) != entry["records"] or not all(isinstance(row, dict) for row in records):
        raise ValueError("Unexpected SRD records: " + entry["path"])
    if entry.get("expected_git_sha"):
        digest = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
        if digest != entry["expected_git_sha"] or len(raw) != entry["bytes"]:
            raise ValueError("Upstream SRD checksum mismatch: " + entry["path"])
    elif hashlib.sha256(raw).hexdigest() != entry["sha256"]:
        raise ValueError("Official excerpt checksum mismatch: " + entry["path"])
    return hashlib.sha256(raw).hexdigest()


def import_snapshot(destination=DESTINATION, *, offline=False):
    destination = Path(destination).resolve()
    lock = json.loads((destination / "source-lock.json").read_text(encoding="utf-8"))
    if lock["id"] != "dnd5e-srd-2024" or lock["revision"] != REVISION:
        raise ValueError("Unexpected SRD snapshot")
    entries = []
    for entry in lock["files"]:
        target = (destination / entry["path"]).resolve()
        if not target.is_relative_to(destination):
            raise ValueError("Knowledge path outside base")
        if offline or entry.get("vendored_excerpt"):
            raw = target.read_bytes()
        else:
            prefix = f"https://raw.githubusercontent.com/5e-bits/5e-srd-api/{REVISION}/packages/5e-database/src/2024/en/"
            if not entry["url"].startswith(prefix):
                raise ValueError("Unexpected SRD download destination")
            request = Request(entry["url"], headers={"User-Agent": "DungeonBot-SRD-importer"})
            with urlopen(request, timeout=60) as response:
                raw = response.read(12_000_001)
            if len(raw) > 12_000_000:
                raise ValueError("SRD download too large")
        checksum = verify_content(entry, raw)
        if not offline and not entry.get("vendored_excerpt"):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
        entries.append({**{key: value for key, value in entry.items() if key not in {"ends_with_newline", "bytes"}}, "sha256": checksum})
    manifest = {**lock, "files": entries}
    (destination / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    manifest = import_snapshot(offline=args.offline)
    print(json.dumps({"base": manifest["id"], "revision": manifest["revision"], "files": len(manifest["files"]),
                      "records": sum(file["records"] for file in manifest["files"])}))


if __name__ == "__main__":
    main()
