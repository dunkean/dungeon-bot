"""Vendor the immutable 2014 SRD database, never execute upstream code."""
import concurrent.futures
import hashlib
import json
from pathlib import Path

import httpx

REVISION = "a6212beb4b278917c2cff41c2b04c4ef4f3e0d6f"
REPOSITORY = "https://github.com/5e-bits/5e-database"
DESTINATION = Path(__file__).resolve().parents[1] / "knowledge/systems/dnd5e-srd-2014"
ATTRIBUTION = (
    'This work includes material taken from the System Reference Document 5.1 (“SRD 5.1”) '
    'by Wizards of the Coast LLC and available at https://dnd.wizards.com/resources/systems-reference-document. '
    'The SRD 5.1 is licensed under the Creative Commons Attribution 4.0 International License '
    'available at https://creativecommons.org/licenses/by/4.0/legalcode.'
)


def main():
    with httpx.Client(timeout=60, follow_redirects=True) as client:
        tree = client.get(f"https://api.github.com/repos/5e-bits/5e-database/git/trees/{REVISION}?recursive=1")
        tree.raise_for_status()
        paths = sorted(item["path"] for item in tree.json()["tree"] if
            item["path"].startswith(("src/2014/en/", "src/2014/fr-FR/")) and item["path"].endswith(".json"))
        if not paths:
            raise RuntimeError("Upstream snapshot contains no SRD records")

        def fetch(path):
            url = f"https://raw.githubusercontent.com/5e-bits/5e-database/{REVISION}/{path}"
            response = client.get(url)
            response.raise_for_status()
            content = response.content
            if len(content) > 12_000_000:
                raise ValueError("Unexpectedly large SRD file")
            records = response.json()
            if not isinstance(records, list) or not all(isinstance(row, dict) for row in records):
                raise ValueError("Expected an array of SRD records")
            relative = Path("upstream") / Path(path).relative_to("src/2014")
            target = DESTINATION / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            return {"path": relative.as_posix(), "url": url, "sha256": hashlib.sha256(content).hexdigest(),
                    "source_url": f"{REPOSITORY}/blob/{REVISION}/{path}",
                    "category": Path(path).stem.removeprefix("5e-SRD-").lower(),
                    "records": len(records), "language": "fr" if "/fr-FR/" in path else "en"}

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            files = list(pool.map(fetch, paths))
        license_response = client.get(f"https://raw.githubusercontent.com/5e-bits/5e-database/{REVISION}/LICENSE.md")
        license_response.raise_for_status()
        (DESTINATION / "UPSTREAM_LICENSE.md").write_bytes(license_response.content)
    manifest = {"schema_version": 1, "id": "dnd5e-srd-2014", "system": "dnd5e", "edition": "2014 / SRD 5.1",
                "name": "D&D 5e — SRD 2014", "languages": ["fr", "en"], "repository": REPOSITORY,
                "revision": REVISION, "content_license": "CC-BY-4.0 (SRD 5.1)",
                "database_license": "MIT", "attribution": ATTRIBUTION, "files": files}
    manifest["search_aliases"] = {"gobelin": ["goblin"], "gobelins": ["goblin"], "orque": ["orc"],
                                  "orques": ["orc"], "elfe": ["elf"], "nain": ["dwarf"], "dragon": ["dragon"],
                                  "zombie": ["zombie"], "squelette": ["skeleton"], "ogre": ["ogre"]}
    manifest["agent_categories"] = {"lore": ["monsters", "races", "subraces", "alignments", "languages", "backgrounds", "magic-items", "traits"]}
    manifest["agent_boosts"] = {"lore": {"monsters": 30}, "rules": {"rule-sections": 1}}
    manifest["query_stop_phrases"] = ["donjons et dragons", "dungeons and dragons", "d&d", "dd5"]
    (DESTINATION / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (DESTINATION / "NOTICE.md").write_text("# D&D 5e SRD database\n\n" + ATTRIBUTION +
        "\n\nDatabase structure and translations: 5e-bits/5e-database contributors, MIT; see UPSTREAM_LICENSE.md.\n"
        f"\nImmutable source: {REPOSITORY}/tree/{REVISION}/src/2014\n"
        "\nSource JSON is preserved unchanged. DungeonBot adds an index, passage splitting and search aliases.\n"
        "French coverage is incomplete upstream; English records are retained as fallback.\n", encoding="utf-8")
    print(json.dumps({"revision": REVISION, "files": len(files), "records": sum(file["records"] for file in files)}))


if __name__ == "__main__":
    main()
