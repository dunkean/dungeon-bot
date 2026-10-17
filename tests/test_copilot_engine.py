"""Offline assistant behavior: traceable facts, proposed canon, deterministic lexicon."""
import unittest

from dungeonbot_knowledge.copilot import (
    apply_lexicon,
    help_now,
    recap,
    scene_brief,
    suggestions,
    transcript_proposals,
)
from dungeonbot_knowledge.scenario import parse_document, retrieve

DOCUMENT = """## Le port de Valombre
Le phare est éteint.
### PNJ : Néra
Elle attend avec la clé de cuivre.
### Indice : le sceau
Le sceau est gravé sous la clé.
### Test : rassurer Néra
DD 12. Elle accepte de parler.
## Le phare
La porte est verrouillée.
"""


def line(identifier="u1", text="Nous promettons de retrouver son frère.", revision=1, **extra):
    return {"id": identifier, "text": text, "revision": revision, "needs_review": False, **extra}


class CopilotEngineTests(unittest.TestCase):
    def setUp(self):
        self.doc = parse_document("doc", "phare.md", DOCUMENT)
        self.context = retrieve([self.doc], "Néra clé cuivre Valombre", current_scene_id=self.doc["scenes"][0]["id"])

    def test_brief_only_uses_explicit_headings_and_preserves_line_references(self):
        brief = scene_brief(self.context["current_scene"])
        self.assertEqual(len(brief["people"]), 1)
        self.assertIn("Néra", brief["people"][0]["title"])
        clue = brief["clues"][0]
        self.assertEqual(clue["source"]["line_start"], 5)
        self.assertEqual(clue["source"]["line_end"], 6)
        self.assertFalse(clue["discovered"])
        self.assertTrue(scene_brief(self.context["current_scene"], [clue["id"]])["clues"][0]["discovered"])
        changed = {**self.context["current_scene"], "source": {**self.doc["scenes"][0]["source"], "revision": "changed"}}
        self.assertFalse(scene_brief(changed, [clue["id"]])["clues"][0]["discovered"])
        self.assertEqual(scene_brief(None)["people"], [])

    def test_transcript_never_implicitly_becomes_confirmed_or_shared(self):
        notes = transcript_proposals([line(), line("uncertain", needs_review=True)])
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["kind"], "promise")
        self.assertEqual(notes[0]["status"], "rumor")
        self.assertEqual(notes[0]["visibility"], "gm")
        self.assertEqual(notes[0]["body"], line()["text"])
        self.assertEqual(notes[0]["sources"][0]["revision"], "1")
        self.assertNotEqual(notes[0]["id"], transcript_proposals([line(revision=2)])[0]["id"])

    def test_recap_samples_beginning_and_end_and_handles_short_empty_sessions(self):
        rows = [line(str(i), f"Nous décidons de rejoindre le lieu {i}.") for i in range(1000)]
        result = recap(rows, self.context)
        self.assertIn("lieu 0.", result["summary"][0]["text"])
        self.assertIn("lieu 999.", result["summary"][-1]["text"])
        self.assertEqual(len(result["summary"]), 10)
        self.assertEqual(len(recap(rows[:3], self.context)["summary"]), 3)
        self.assertEqual(recap([], {})["summary"], [])
        self.assertLessEqual(len(result["proposals"]), 12)

    def test_suggestions_explain_matches_and_keep_source_revision(self):
        result = suggestions(self.context, [line(text="Néra nous montre la clé de cuivre.")], [])
        self.assertTrue(result)
        self.assertIn("mentionnent", result[0]["reason"])
        self.assertEqual(result[0]["sources"][0]["revision"], self.doc["revision"])
        self.assertLessEqual(len(result), 5)

    def test_lexicon_is_one_pass_bounded_and_rejects_ambiguous_aliases(self):
        entries = [{"title": "Néra", "aliases": ["Neira"]}, {"title": "Valombre", "aliases": ["Val ombre"]}]
        result, edits = apply_lexicon("NEIRA vient de Val ombre ; xxNeiraxx reste intact.", entries)
        self.assertEqual(result, "Néra vient de Valombre ; xxNeiraxx reste intact.")
        self.assertEqual(len(edits), 2)
        original = "Neira"
        changed, _ = apply_lexicon(original, [{"title": "Nera", "aliases": ["Neira"]}, {"title": "Néra", "aliases": ["Nera"]}])
        self.assertEqual(changed, "Nera")
        self.assertEqual(original, "Neira")
        long_text = "aaa " * 3000
        self.assertEqual(apply_lexicon(long_text, [{"title":"N" * 100,"aliases":["aaa"]}]), (long_text, []))
        with self.assertRaises(ValueError):
            apply_lexicon("", [*entries, {"title": "Quelqu’un d’autre", "aliases": ["neira"]}])

    def test_improvisation_separates_ideas_from_facts_and_can_abstain(self):
        result = help_now("improvise", "", {}, [], [])
        self.assertEqual(result["facts"], [])
        self.assertEqual(len(result["ideas"]), 3)
        self.assertEqual(result["method"], "extractive_and_templates")
        self.assertTrue(help_now("retrieve", "introuvable", {}, [], [])["not_found"])
        result = help_now("retrieve", "promettons", {}, [line()], [])
        self.assertFalse(result["not_found"])
        self.assertEqual(result["facts"][0]["status"], "utterance")


if __name__ == "__main__":
    unittest.main()
