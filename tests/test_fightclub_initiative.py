import unittest
from pathlib import Path

from dungeonbot_knowledge.fightclub import parse_fightclub
from dungeonbot_knowledge.initiative import advance, ordered, public_state

SAMPLE = (Path(__file__).resolve().parents[1] / "examples/characters/fightclub-demo.xml").read_bytes()


class FightClubTests(unittest.TestCase):
    def test_real_export_shape_and_unknown_fields_preserved(self):
        sheet = parse_fightclub(SAMPLE)
        self.assertEqual(sheet["name"], "Kael du phare")
        self.assertEqual(sheet["abilities_base"]["dex"], 16)
        self.assertEqual(sheet["classes"], [{"name": "Guerrier", "level": 3}])
        self.assertEqual(sheet["hp_max"], 28)
        self.assertEqual(sheet["initiative_bonus"], 3)
        self.assertFalse(sheet["initiative_estimated"])
        self.assertIn("item", [node["tag"] for node in sheet["fields"]["children"]])

    def test_missing_initiative_is_explicitly_estimated_and_missing_level_defaults_one(self):
        sheet = parse_fightclub(b"<pc version='5'><character><name>Test</name><abilities>8,9,10,11,12,13</abilities><class><name>Rogue</name></class></character></pc>")
        self.assertEqual(sheet["initiative_bonus"], -1)
        self.assertTrue(sheet["initiative_estimated"])
        self.assertEqual(sheet["classes"][0]["level"], 1)
        self.assertTrue(any("estim" in w for w in sheet["warnings"]))

    def test_entities_compendium_multiple_characters_and_bad_stats_rejected(self):
        for raw in [b"<!DOCTYPE pc [<!ENTITY x 'boom'>]><pc><character><name>&x;</name></character></pc>",
            b"<compendium version='5'><monster/></compendium>",
            b"<pc><character><name>A</name></character><character><name>B</name></character></pc>",
            b"<character><name>A</name><abilities>1,2</abilities></character>",
            b"<character><name>A</name><initiative>NaN</initiative></character>",
            b"x" * 1_000_001]:
            with self.assertRaises(ValueError):
                parse_fightclub(raw)
        with self.assertRaises(ValueError):
            parse_fightclub("<!DOCTYPE pc><pc/>".encode("utf-16"))

    def test_utf16_valid_and_import_does_not_execute_embedded_html(self):
        sheet = parse_fightclub("<character><name>Éline</name><notes>&lt;script&gt;bad()&lt;/script&gt;</notes></character>".encode("utf-16"))
        self.assertEqual(sheet["name"], "Éline")
        self.assertIn("<script>", sheet["fields"]["children"][1]["text"])


class InitiativeTests(unittest.TestCase):
    def setUp(self):
        self.entries = [{"id": "a", "initiative": 10, "tie_break": 2, "hidden": False, "name": "A"},
                        {"id": "b", "initiative": 10, "tie_break": 3, "hidden": True, "name": "SECRET"},
                        {"id": "c", "initiative": 20, "tie_break": 0, "hidden": False, "name": "C"}]

    def test_order_ties_round_wrap_previous_and_removed_actor_recovery(self):
        self.assertEqual([r["id"] for r in ordered(self.entries)], ["c", "b", "a"])
        self.assertEqual(advance(self.entries, "c", 1), ("b", 1))
        self.assertEqual(advance(self.entries, "a", 1), ("c", 2))
        self.assertEqual(advance(self.entries, "c", 2, -1), ("a", 1))
        self.assertEqual(advance(self.entries, "c", 1, -1), ("c", 1))
        self.assertEqual(advance(self.entries, "removed", 4), ("c", 4))
        with self.assertRaises(ValueError):
            advance([], None, 0)

    def test_hidden_actor_not_in_player_payload_but_visible_to_gm(self):
        player = public_state(self.entries, "b", 2, manager=False)
        self.assertEqual([e["id"] for e in player["entries"]], ["c", "a"])
        self.assertIsNone(player["active_entry_id"])
        self.assertTrue(player["waiting_for_md"])
        self.assertNotIn("SECRET", str(player))
        gm = public_state(self.entries, "b", 2, manager=True)
        self.assertEqual(len(gm["entries"]), 3)
        self.assertEqual(gm["active_entry_id"], "b")


if __name__ == "__main__":
    unittest.main()
