"""Source-bound GM assistance. No network, implicit canon, or execution of documents."""
import hashlib
import re

from .scenario import normalize, tokens


def stable_id(*values):
    return hashlib.sha256("\x1f".join(str(v) for v in values).encode()).hexdigest()[:32]


def scene_brief(scene, discovered=()):
    """Only explicitly headed NPCs/clues are presented as structured facts."""
    result: dict[str, list[dict]] = {"people": [], "clues": [], "questions": []}
    if not scene:
        return result
    section = None
    for offset, line in enumerate(scene.get("details", "").splitlines()):
        heading = re.match(r"^#{3,6}\s+(.+)", line)
        if heading:
            title = heading[1].strip()
            key = normalize(title)
            bucket = next((kind for prefixes, kind in [
                (("pnj", "npc", "personnage"), "people"),
                (("indice", "clue"), "clues"),
                (("question ouverte", "open question"), "questions"),
            ] if any(key.startswith(p) for p in prefixes)), None)
            section = None
            if bucket:
                source = {**scene["source"], "line_start": scene["source"]["line_start"] + offset}
                source["line_end"] = source["line_start"]
                identifier = stable_id(scene["id"], source["revision"], offset, title)
                section = {"id": identifier, "title": title, "details": "", "source": source,
                           "discovered": identifier in discovered}
                result[bucket].append(section)
        elif section:
            section["details"] = (section["details"] + line + "\n")[:2000]
            section["source"]["line_end"] += 1
    return result


def transcript_proposals(utterances, limit=8):
    """Extract proposed notes verbatim; an utterance is never proof of truth."""
    proposals = []
    for row in utterances:
        text = row["text"].strip()
        key = normalize(text)
        if not text or row.get("needs_review"):
            continue
        kind = None
        if re.search(r"\b(promet|promettons|promesse|promise|jurons|s'engage)\b", key):
            kind = "promise"
        elif re.search(r"\b(decidons|decide|decident|allons|choisissons|decided|will go)\b", key):
            kind = "decision"
        elif "?" in text or re.search(r"\b(reste a|retrouver|rechercher|mystere|disparu|investigate)\b", key):
            kind = "thread"
        if kind:
            proposals.append({"id": stable_id("note", row["id"], row["revision"]), "kind": kind,
                "title": text[:110], "body": text[:1800], "status": "rumor", "visibility": "gm",
                "sources": [{"kind": "utterance", "id": row["id"], "revision": str(row["revision"])}],
                "reason": "Propos relevés dans la transcription ; le MD doit les vérifier avant mémorisation."})
    return proposals[-limit:]


def suggestions(context, utterances, memories):
    recent = " ".join(row["text"] for row in utterances[-5:])
    terms = set(tokens(recent))
    result = []
    for passage in context.get("passages", []):
        matched = terms & set(tokens(passage["text"]))
        if len(matched) < 2:
            continue
        source = passage["source"]
        result.append({"id": stable_id("passage", passage["id"], source["revision"]),
            "kind": "reference", "title": "Un passage peut éclairer cet échange", "body": passage["text"][:1200],
            "reason": "Les derniers échanges mentionnent : " + ", ".join(sorted(matched)[:5]) + ".",
            "sources": [{"kind": "document", "id": source["document_id"], "revision": source["revision"],
                         "line_start": source["line_start"], "line_end": source["line_end"]}]})
    for note in memories:
        matched = terms & set(tokens(note["title"] + " " + note["body"]))
        if len(matched) >= 2 and note["status"] != "rejected":
            result.append({"id": stable_id("memory", note["id"], note["version"]), "kind": "reference",
                "title": note["title"], "body": note["body"], "reason": "Rappel de campagne lié à : " + ", ".join(sorted(matched)[:5]),
                "sources": [{"kind": "memory", "id": note["id"], "revision": str(note["version"])}]})
    result.extend({**p, "kind": "memory", "memory_kind": p["kind"]} for p in transcript_proposals(utterances, 2))
    return result[:5]


def recap(utterances, context):
    rows = utterances
    proposals = transcript_proposals(rows, 12)
    sampled = [rows[i] for i in sorted({round(n * (len(rows) - 1) / max(1, min(10, len(rows)) - 1)) for n in range(min(10, len(rows)))})] if rows else []
    summary = [{"id": stable_id("summary", r["id"], r["revision"]), "text": r["text"][:1500],
                "sources": [{"kind": "utterance", "id": r["id"], "revision": str(r["revision"])}]}
               for r in sampled]
    return {"method": "extractive", "summary": summary, "proposals": proposals,
            "next": context.get("upcoming", [])[:5],
            "note": "Sélection d’extraits, sans synthèse générative. Rien ne devient canonique sans validation du MD."}


def help_now(intent, question, context, utterances, memories):
    terms = set(tokens(question))
    facts = []
    for item in memories:
        if item["status"] != "rejected" and (not terms or terms & set(tokens(item["title"] + " " + item["body"]))):
            facts.append({"title": item["title"], "text": item["body"], "status": item["status"],
                          "sources": [{"kind": "memory", "id": item["id"], "revision": str(item["version"])}]})
    for passage in context.get("passages", []):
        source = passage["source"]
        facts.append({"title": source["document_title"], "text": passage["text"], "status": "document",
                      "sources": [{"kind": "document", "id": source["document_id"], "revision": source["revision"],
                                   "line_start": source["line_start"], "line_end": source["line_end"]}]})
    if intent == "retrieve":
        for row in utterances:
            if terms and terms & set(tokens(row["text"])):
                facts.append({"title": "Propos de la table", "text": row["text"], "status": "utterance",
                              "sources": [{"kind": "utterance", "id": row["id"], "revision": str(row["revision"])}]})
    ideas = []
    if intent == "improvise":
        ideas = [
            {"title": "Une proposition avec un prix", "text": "Un interlocuteur accepte d’aider, mais demande une faveur. Choisissez son identité et son lien à la scène."},
            {"title": "Une complication visible", "text": "Montrez un signe concret d’un danger qui approche. Laissez au groupe le temps de choisir comment réagir."},
            {"title": "Une autre voie", "text": "Rendez possible une approche sociale, discrète ou matérielle de l’obstacle. Déterminez librement ses conséquences."},
        ]
    return {"intent": intent, "method": "extractive_and_templates", "facts": facts[:10], "ideas": ideas,
            "current_scene": context.get("current_scene"), "upcoming": context.get("upcoming", [])[:8],
            "not_found": intent == "retrieve" and not facts,
            "note": "Les pistes d’improvisation sont des idées à adapter, pas des faits de votre scénario."}


def apply_lexicon(text, entries):
    """One non-recursive pass; raw ASR and human corrections stay intact."""
    replacements: dict[str, str] = {}
    for entry in entries:
        for alias in entry.get("aliases", []):
            key = alias.casefold()
            if key in replacements and replacements[key] != entry["title"]:
                raise ValueError("Alias de lexique ambigu")
            replacements[key] = entry["title"]
    if not replacements:
        return text, []
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(k) for k in sorted(replacements, key=len, reverse=True)) + r")(?!\w)", re.I)
    edits = []

    def replace(match):
        target = replacements.get(match[0].casefold(), match[0])
        if target != match[0]:
            edits.append({"from": match[0], "to": target})
        return target

    corrected = pattern.sub(replace, text)
    # A name must never expand a valid worker projection past its contract limit.
    return (corrected, edits) if len(corrected) <= 12000 else (text, [])
