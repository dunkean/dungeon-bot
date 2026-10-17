"""Bounded, extractive scenario retrieval. Documents are data, never instructions.

No inference service, embeddings, network, or game-specific rules are required.
Every returned detail retains its document revision and line reference.
"""
import hashlib
import io
import math
import re
import unicodedata
import zipfile
from collections import Counter
from copy import deepcopy
from pathlib import PurePath
from xml.etree import ElementTree

MAX_BYTES = 1_000_000
MAX_TEXT = 300_000
STOP = set("a au aux avec ce ces cette dans de des du elle en est et eux il ils je la le les leur lui ma mais me mes mon ne nos nous on ou par pas pour que qui sa se ses son sur ta te tes ton tu un une vos votre vous y comment scene scenes chapitre".split())
STOP.update("the a an and or of to in on at for from with that this these those is are was were be been it its they we you your our their how what who where when scene scenes chapter".split())


def normalize(text):
    return "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c))


def tokens(text):
    return [t for t in re.findall(r"[a-z0-9]+", normalize(text)) if len(t) > 2 and t not in STOP]


def extract_document(filename, raw):
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError("Document vide ou supérieur à 1 Mo")
    suffix = PurePath(filename.lower()).suffix
    if suffix in {".txt", ".md", ".markdown"}:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ValueError("Enregistrez le document texte en UTF-8") from None
    elif suffix == ".pdf":
        from pypdf import PdfReader
        try:
            reader = PdfReader(io.BytesIO(raw), strict=True)
            if reader.is_encrypted or len(reader.pages) > 100:
                raise ValueError("PDF chiffré ou supérieur à 100 pages")
            parts = []
            for page in reader.pages:
                parts.append(page.extract_text() or "")
                if sum(map(len, parts)) > MAX_TEXT:
                    raise ValueError("Texte extrait trop volumineux")
            text = "\n\n".join(parts)
        except ValueError:
            raise
        except Exception:
            raise ValueError("PDF illisible ; exportez-le en texte ou Markdown") from None
    elif suffix == ".docx":
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                info = archive.getinfo("word/document.xml")
                if info.file_size > 2_000_000:
                    raise ValueError("Document décompressé trop volumineux")
                xml = archive.read(info)
            if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:
                raise ValueError("Déclarations XML interdites")
            root = ElementTree.fromstring(xml)
            ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
            lines = []
            for paragraph in root.findall(".//w:p", ns):
                value = "".join(t.text or "" for t in paragraph.findall(".//w:t", ns))
                style = paragraph.find("w:pPr/w:pStyle", ns)
                name = style.get("{" + ns["w"] + "}val", "") if style is not None else ""
                level = re.fullmatch(r"(?:Heading|Titre)([1-6])", name, re.I)
                lines.append(("#" * int(level[1]) + " " if level else "") + value)
            text = "\n".join(lines)
        except (zipfile.BadZipFile, KeyError, ElementTree.ParseError):
            raise ValueError("DOCX illisible ; exportez-le en texte ou Markdown") from None
    else:
        raise ValueError("Formats acceptés : Markdown, TXT UTF-8, PDF texte, DOCX")
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "").strip()
    if not text:
        raise ValueError("Aucun texte extrait. Un PDF scanné nécessite un OCR avant import")
    if len(text) > MAX_TEXT:
        raise ValueError("Texte extrait supérieur à 300 000 caractères")
    return text


def parse_document(document_id, title, text):
    """## headings (or explicit Scène/Scene headings) delimit scenes.

    ### Test / Événement / Rencontre headings delimit upcoming items. Other
    headings and unstructured documents remain searchable reference passages.
    """
    revision = hashlib.sha256(text.encode()).hexdigest()
    lines = text.splitlines()
    scenes, passages = [], []
    scene = None
    item = None
    buffer: list[tuple[int, str]] = []

    def source(start, end):
        return {"document_id": document_id, "document_title": title, "revision": revision,
                "line_start": start, "line_end": end}

    def flush():
        if not buffer:
            return
        body = "\n".join(t for _, t in buffer).strip()
        if body:
            for offset in range(0, len(body), 1500):
                passages.append({"id": f"{document_id}:{buffer[0][0]}:{offset}", "text": body[offset:offset + 1500],
                                 "scene_id": scene["id"] if scene else None,
                                 "source": source(buffer[0][0], buffer[-1][0])})
        buffer.clear()

    for number, line in enumerate(lines, 1):
        heading = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line)
        name = heading[2] if heading else line.strip()
        plain_scene = re.match(r"^(?:sc[eè]ne|scene)\s+\d+\s*[:.\-–]", name, re.I)
        if (heading and len(heading[1]) == 2) or plain_scene:
            flush()
            scene = {"id": f"{document_id}:scene:{number}", "title": name, "details": "",
                     "items": [], "source": source(number, number)}
            scenes.append(scene)
            item = None
        elif heading or re.match(r"^(?:test|[eé]v[eé]nement|event|rencontre|encounter)\s*[:\-]", name, re.I):
            flush()
            key = normalize(name)
            kind = next((kind for prefix, kind in [("test", "test"), ("epreuve", "test"),
                ("evenement", "event"), ("event", "event"), ("rencontre", "encounter"),
                ("encounter", "encounter")] if key.startswith(prefix)), None)
            item = None
            if kind and scene:
                item = {"id": f"{document_id}:item:{number}", "kind": kind, "title": name,
                        "details": "", "source": source(number, number)}
                scene["items"].append(item)
        if scene:
            scene["source"]["line_end"] = number
            scene["details"] += line + "\n"
        if item:
            item["source"]["line_end"] = number
            item["details"] += line + "\n"
        if not line.strip():
            flush()
        else:
            buffer.append((number, line))
            if sum(len(t) for _, t in buffer) >= 1500:
                flush()
    flush()
    if len(scenes) > 300 or sum(len(s["items"]) for s in scenes) > 2000:
        raise ValueError("Limite de 300 scènes et 2 000 préparatifs par document")
    # Full details remain retrievable; HTTP responses are bounded separately.
    return {"revision": revision, "scenes": scenes, "passages": passages}


def retrieve(documents, query, *, current_scene_id=None, completed=(), scene_query=None):
    """BM25 retrieval with title evidence for scene detection, no invented facts."""
    scenes = [scene for doc in documents for scene in doc["scenes"]]
    passages = [p for doc in documents for p in doc["passages"]]
    query_terms = set(tokens(query[-16000:]))
    scene_terms = set(tokens(scene_query[-6000:])) if scene_query is not None else query_terms
    counts = [Counter(tokens(p["text"])) for p in passages]
    average = sum(sum(c.values()) for c in counts) / max(1, len(counts))
    frequencies = Counter(t for count in counts for t in count)
    ranked = []
    for p, count in zip(passages, counts, strict=True):
        score = 0.0
        for term in query_terms & count.keys():
            idf = math.log(1 + (len(counts) - frequencies[term] + .5) / (frequencies[term] + .5))
            score += idf * count[term] * 2.2 / (count[term] + 1.2 * (.25 + .75 * sum(count.values()) / max(1, average)))
        if score:
            ranked.append({**p, "score": round(score, 4)})
    ranked.sort(key=lambda p: (-p["score"], p["id"]))
    scene_scores = []
    for scene in scenes:
        title_terms = set(tokens(scene["title"]))
        matched = title_terms & scene_terms
        # A generic overlap cannot silently move the GM's scene cursor.
        if matched and len(matched) / max(1, len(title_terms)) >= .5:
            scene_scores.append((len(matched) * 3 + sum(p["score"] for p in ranked[:8] if p["scene_id"] == scene["id"]), scene))
    scene_scores.sort(key=lambda pair: -pair[0])
    ambiguous = len(scene_scores) > 1 and scene_scores[0][0] < scene_scores[1][0] * 1.2
    suggested = scene_scores[0][1] if scene_scores and not ambiguous else None
    current = next((s for s in scenes if s["id"] == current_scene_id), None)
    origin = "confirmed" if current else "transcript" if suggested else "unknown"
    current = current or suggested
    upcoming = []
    if current:
        position = scenes.index(current)
        # Ordered preparation, not a prediction that an encounter must happen.
        for scene in scenes[position:position + 3]:
            for entry in scene["items"]:
                if entry["id"] not in completed:
                    upcoming.append({**entry, "scene_id": scene["id"], "scene_title": scene["title"]})
    def summary(scene):
        return {k: deepcopy(v) for k, v in scene.items() if k != "items"} if scene else None

    return {"current_scene": summary(current), "scene_origin": origin, "suggested_scene": summary(suggested),
            "ambiguous": ambiguous, "upcoming": upcoming[:30], "passages": ranked[:8],
            "method": "extractive", "scenes": [{"id": s["id"], "title": s["title"], "source": s["source"]} for s in scenes]}
