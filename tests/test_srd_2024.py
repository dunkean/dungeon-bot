"""Offline corpus and retrieval regression checks; no API, host, or ML startup."""
import hashlib
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dungeonbot_knowledge import Catalog
from fetch_srd_2024 import DESTINATION, REVISION, import_snapshot

CURRENT = "dnd5e-srd-2024"
LEGACY = "dnd5e-srd-2014"
ROOT = Path(__file__).resolve().parents[1]


class UpdatedSRDTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = Catalog()

    def test_exact_upstream_snapshot_and_official_excerpt_provenance(self):
        manifest = self.store.get(CURRENT)
        self.assertEqual(manifest["revision"], REVISION)
        upstream = [entry for entry in manifest["files"] if not entry.get("vendored_excerpt")]
        self.assertEqual(len(upstream), 25)
        self.assertEqual(sum(entry["records"] for entry in upstream), 2013)
        for entry in manifest["files"]:
            raw = (DESTINATION / entry["path"]).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), entry["sha256"])
            if entry in upstream:
                self.assertEqual(hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest(), entry["expected_git_sha"])
            else:
                self.assertEqual(entry["source_edition"], "SRD 5.2.1")
                self.assertIn("#page=", entry["source_url"])

    def test_default_is_latest_but_2014_is_still_selectable(self):
        self.assertEqual(self.store.default_id(), CURRENT)
        choices = self.store.list()
        self.assertEqual(choices[0]["id"], CURRENT)
        self.assertTrue(choices[0]["is_default"])
        self.assertFalse(next(base for base in choices if base["id"] == LEGACY)["is_default"])
        self.assertFalse(choices[0]["coverage"]["official_french_pdf_included"])
        self.assertEqual(choices[0]["coverage"]["structured_languages"], ["en"])

    def test_2024_exhaustion_and_weapon_mastery_do_not_mix_with_2014(self):
        current = self.store.search(CURRENT, "How does exhaustion work?")[0]
        self.assertEqual(current["record_id"], "exhaustion")
        self.assertIn("2 times your Exhaustion level", current["excerpt"])
        self.assertEqual(self.store.search(CURRENT, "How does weapon mastery Nick work?")[0]["record_id"], "nick")
        self.assertEqual(self.store.search(LEGACY, "Nick"), [])
        self.assertEqual(current["base_id"], CURRENT)
        self.assertNotEqual(self.store.get(LEGACY)["revision"], current["revision"])

    def test_french_questions_find_current_edition_sources(self):
        hits = self.store.search(CURRENT, "Comment fonctionne la concentration ?")
        self.assertEqual(hits[0]["record_id"], "concentration")
        self.assertEqual(hits[0]["language"], "fr")
        self.assertIn("DD maximal de 30", hits[0]["excerpt"])
        self.assertTrue(hits[0]["source_url"].endswith("#page=190"))
        fireball = self.store.search(CURRENT, "Combien de dégâts inflige boule de feu ?")[0]
        self.assertEqual(fireball["record_id"], "fireball")
        self.assertIn("8d6", fireball["excerpt"])
        self.assertEqual(self.store.search(CURRENT, "Que fait la condition aveuglé ?")[0]["record_id"], "blinded")
        self.assertEqual(self.store.search(CURRENT, "Qui est Elminster ?", agent="lore"), [])
        self.assertEqual(self.store.search(CURRENT, "Combien de dégâts inflige le sort zyxquux inédit ?"), [])

    def test_legacy_retrieval_and_citations_remain_valid(self):
        for question, expected in [("Comment fonctionne la concentration ?", "casting-a-spell"),
                                   ("Combien de dégâts inflige boule de feu ?", "fireball"),
                                   ("Que fait la condition aveuglé ?", "blinded")]:
            hits = self.store.search(LEGACY, question)
            self.assertEqual(hits[0]["record_id"], expected)
            self.store.validate_citations(LEGACY, self.store.get(LEGACY)["revision"],
                [{key: value for key, value in hit.items() if key not in {"score", "record_id"}} for hit in hits])
        with self.assertRaisesRegex(ValueError, "Unverifiable"):
            self.store.validate_citations(LEGACY, self.store.get(LEGACY)["revision"], [
                {key: value for key, value in self.store.search(CURRENT, "fireball")[0].items() if key not in {"score", "record_id"}}])

    def test_offline_import_never_contacts_network(self):
        with patch("fetch_srd_2024.urlopen", side_effect=AssertionError("Network forbidden")):
            manifest = import_snapshot(offline=True)
        self.assertEqual(sum(entry["records"] for entry in manifest["files"]), 2016)

    def test_corrupt_data_is_rejected_without_changing_the_manifest(self):
        temporary_root = ROOT / "data"
        temporary_root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="srd-integrity-", dir=temporary_root) as directory:
            target = Path(directory).resolve()
            self.assertTrue(target.is_relative_to(temporary_root.resolve()))
            shutil.copytree(DESTINATION, target / "base")
            original = (target / "base/manifest.json").read_bytes()
            (target / "base/en/5e-SRD-Conditions.json").write_text("[]", encoding="utf-8")
            with self.assertRaises(ValueError):
                import_snapshot(target / "base", offline=True)
            self.assertEqual((target / "base/manifest.json").read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
