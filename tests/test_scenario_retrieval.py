"""CPU-only tests; runnable with unittest without the API dependency stack."""
import io
import unittest
import zipfile
from pathlib import Path

from dungeonbot_knowledge.scenario import extract_document, parse_document, retrieve

SAMPLE = (Path(__file__).resolve().parents[1] / "examples/scenarios/le-phare-des-brumes.md").read_text(encoding="utf-8")


class ScenarioRetrievalTests(unittest.TestCase):
    def setUp(self):
        self.document = parse_document("doc-a", "phare.md", SAMPLE)

    def test_scene_and_upcoming_have_real_details_and_line_citations(self):
        result = retrieve([self.document], "Nous arrivons au port de Valombre, allons voir Néra.")
        self.assertIn("Valombre", result["current_scene"]["title"])
        self.assertEqual(result["scene_origin"], "transcript")
        self.assertEqual([i["kind"] for i in result["upcoming"]], ["test", "event", "encounter", "test"])
        self.assertIn("Difficulté prévue par le MD : 12", result["upcoming"][0]["details"])
        for passage in result["passages"]:
            source = passage["source"]
            self.assertEqual(source["document_id"], "doc-a")
            original = "\n".join(SAMPLE.splitlines()[source["line_start"] - 1:source["line_end"]])
            self.assertIn(passage["text"], original)
            self.assertEqual(source["revision"], self.document["revision"])

    def test_manual_scene_and_completion_override_detected_scene(self):
        port, crypt = self.document["scenes"]
        result = retrieve([self.document], "Le port de Valombre", current_scene_id=crypt["id"], completed=[crypt["items"][0]["id"]])
        self.assertEqual(result["current_scene"]["id"], crypt["id"])
        self.assertEqual(result["suggested_scene"]["id"], port["id"])
        self.assertEqual(result["scene_origin"], "confirmed")
        self.assertEqual(len(result["upcoming"]), 1)
        self.assertIn("ouvrir la grille", result["upcoming"][0]["title"])

    def test_only_recent_transcript_can_detect_scene_not_a_question_about_future(self):
        result = retrieve([self.document], "Que se passe-t-il dans la crypte des marées ?", scene_query="Le port de Valombre")
        self.assertIn("Valombre", result["current_scene"]["title"])

    def test_unknown_context_does_not_invent_scene_or_encounters(self):
        result = retrieve([self.document], "Zyxquux")
        self.assertIsNone(result["current_scene"])
        self.assertEqual(result["passages"], [])
        self.assertEqual(result["upcoming"], [])

    def test_ambiguous_scene_requires_gm_selection(self):
        doc = parse_document("d", "rooms.md", "## Salle nord\nPierre.\n## Salle sud\nPierre.")
        result = retrieve([doc], "La salle")
        self.assertTrue(result["ambiguous"])
        self.assertIsNone(result["current_scene"])

    def test_reference_documents_and_revision_changes(self):
        reference = parse_document("ref", "notes.md", "Néra conserve la conque brisée dans un coffre bleu.")
        result = retrieve([self.document, reference], "coffre bleu")
        self.assertEqual(result["passages"][0]["source"]["document_id"], "ref")
        updated = parse_document("doc-a", "phare.md", SAMPLE.replace("Valombre", "Solemer"))
        self.assertNotEqual(updated["revision"], self.document["revision"])
        self.assertIsNone(retrieve([], "Néra")["current_scene"])

    def test_text_and_docx_extraction_and_binary_rejection(self):
        self.assertEqual(extract_document("notes.md", b"\xef\xbb\xbfhello\r\nworld"), "hello\nworld")
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>La tour</w:t></w:r></w:p></w:body></w:document>')
        self.assertEqual(extract_document("scene.docx", data.getvalue()), "## La tour")
        for filename, raw in [("x.exe", b"abc"), ("x.md", b"\xff"), ("x.docx", b"broken"), ("x.md", b"x" * 1_000_001)]:
            with self.assertRaises(ValueError):
                extract_document(filename, raw)

    def test_pdf_text_extraction_and_scan_rejection(self):
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        writer = PdfWriter()
        page = writer.add_blank_page(width=300, height=300)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"), NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 20 200 Td (Scene 1: La tour) Tj ET")
        page[NameObject("/Contents")] = writer._add_object(stream)
        output = io.BytesIO()
        writer.write(output)
        self.assertIn("La tour", extract_document("scene.pdf", output.getvalue()))
        blank = PdfWriter()
        blank.add_blank_page(width=100, height=100)
        output = io.BytesIO()
        blank.write(output)
        with self.assertRaisesRegex(ValueError, "OCR"):
            extract_document("scan.pdf", output.getvalue())

    def test_long_line_bounded_passages_and_no_mutation(self):
        doc = parse_document("x", "long.md", "## Une tour\n" + "dragon " * 1000)
        result = retrieve([doc], "Une tour dragon")
        self.assertTrue(all(len(p["text"]) <= 1500 for p in result["passages"]))
        result["current_scene"]["details"] = "changed"
        self.assertNotEqual(doc["scenes"][0]["details"], "changed")


if __name__ == "__main__":
    unittest.main()
