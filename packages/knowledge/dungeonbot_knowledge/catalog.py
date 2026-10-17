import hashlib
import json
import math
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any


def normalized(text):
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c))


STOP = set("a au aux avec ce ces cette cet de des du dans d en et est il ils elle elles le la les l un une ou pour que qui quoi comment combien quel quelle quels quelles qu je tu nous vous on se son sa ses sur ne pas peut peux estce fait font fonctionne fonctionnement inflige infliger effet effets the a an and or of to for is are can does do how what which my your it at in with be rule rules regle regles sort sorts creature creatures".split())
STOP.update("many much deal deals work works decris decrire describe tell me demo".split())


def tokens(text):
    return [word for word in re.findall(r"[a-z0-9]+", normalized(text)) if len(word) > 1 and word not in STOP]


def fingerprint(text):
    return hashlib.sha256(" ".join(re.findall(r"\w+", normalized(text))).encode()).hexdigest()


class QuestionRouter:
    """Conservative routing independent of any one game's vocabulary."""
    QUESTION = re.compile(r"\b(comment|combien|pourquoi|quand|quelle?s?|quels?|qui est|c est quoi|est ce|peut on|puis je|rappelle|explique|decris|describe|tell me|can i|can we|what|how|why|when|who|does|is it)\b")
    LORE = re.compile(r"\b(qui est|qui sont|histoire|origine|lore|decris|decrire|description|culture|religion|dieu|dieux|pantheon|background|history|who is|describe|origin)\b")
    RULES = re.compile(r"\b(regle|regles|degats|desavantage|avantage|concentration|attaque|duree|portee|lancer|jet|sauvegarde|damage|saving|duration|range|spell|rules)\b")

    @classmethod
    def route(cls, text, *, explicit=False):
        clean = normalized(text).replace("'", " ").replace("’", " ").replace("-", " ")
        if not explicit and "?" not in text and not cls.QUESTION.search(clean):
            return []
        lore, rules = bool(cls.LORE.search(clean)), bool(cls.RULES.search(clean))
        if lore and rules:
            return ["rules", "lore"]
        return ["lore" if lore else "rules"]


@dataclass(frozen=True)
class Passage:
    id: str
    title: str
    text: str
    language: str
    category: str
    record_id: str
    source_url: str
    aliases: str

    def citation(self, base_id, revision):
        return {"id": self.id, "title": self.title, "excerpt": self.text,
                "language": self.language, "category": self.category,
                "source_url": self.source_url, "base_id": base_id, "revision": revision}


def flatten(value, prefix=""):
    if isinstance(value, dict):
        return "\n".join(flatten(v, key.replace("_", " ")) for key, v in value.items()
                         if key not in {"url", "index", "image", "updated_at"} and v not in (None, [], {}))
    if isinstance(value, list):
        return "\n".join(flatten(v, prefix) for v in value)
    return (prefix + ": " if prefix else "") + str(value)


def split_passages(text, title, maximum=1600):
    # Split at real SRD section headings, then bounded paragraphs with overlap.
    heading = title
    for section in re.split(r"(?m)(?=^#{1,6} )", text):
        match = re.match(r"^#{1,6} (.+)", section)
        if match:
            heading = title + " — " + match[1].strip()
        while section.strip():
            cut = min(len(section), maximum)
            if len(section) > maximum:
                boundary = section.rfind("\n", maximum // 2, maximum)
                cut = boundary if boundary > 0 else maximum
            yield heading, section[:cut].strip()
            if cut == len(section):
                break
            section = section[max(1, cut - 160):]


class Index:
    def __init__(self, directory, manifest):
        self.manifest = manifest
        records = []
        aliases = defaultdict(set)
        for file in manifest["files"]:
            path = (directory / file["path"]).resolve()
            if not path.is_relative_to(directory.resolve()):
                raise ValueError("Knowledge path outside base")
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != file["sha256"]:
                raise ValueError("Knowledge snapshot checksum mismatch")
            category = file.get("category", path.stem)
            for position, row in enumerate(json.loads(raw)):
                record_id = str(row.get("index") or row.get("class", {}).get("index", "level"))
                if category == "levels" and "level" in row:
                    record_id += "-" + str(row["level"])
                name = str(row.get("name") or record_id)
                aliases[(category, record_id)].add(name)
                records.append((category, record_id, name, row, file["language"], file["path"], position, file.get("source_url", file["url"])))
        passages = []
        for category, record_id, name, row, language, path, position, source in records:
            text = flatten(row)
            for chunk, (heading, content) in enumerate(split_passages(text, name)):
                ident = hashlib.sha256(f"{path}:{position}:{record_id}:{chunk}".encode()).hexdigest()[:24]
                passages.append(Passage(ident, heading, content, language, category, record_id, source,
                                        " | ".join(sorted(aliases[(category, record_id)]))))
        self.passages = passages
        self.by_id = {p.id: p for p in passages}
        self.frequencies = []
        self.postings = defaultdict(list)
        self.lengths = []
        self.title_terms = []
        for index, passage in enumerate(passages):
            words = tokens(passage.text)
            counts = Counter(words)
            self.frequencies.append(counts)
            self.lengths.append(len(words))
            self.title_terms.append(set(tokens(passage.title + " " + passage.aliases)))
            for term in counts.keys() | self.title_terms[-1]:
                self.postings[term].append(index)
        self.average_length = sum(self.lengths) / max(1, len(passages))

    def search(self, query, *, agent="rules", limit=4):
        searchable = normalized(query)
        for phrase, replacement in sorted(self.manifest.get("query_aliases", {}).items(), key=lambda item: -len(item[0])):
            searchable = re.sub(r"(?<!\w)" + re.escape(normalized(phrase)) + r"(?!\w)", normalized(replacement), searchable)
        for phrase in self.manifest.get("query_stop_phrases", []):
            searchable = searchable.replace(normalized(phrase), " ")
        words = set(tokens(searchable))
        for word in list(words):
            words.update(self.manifest.get("search_aliases", {}).get(word, []))
        if not words:
            return []
        candidates = set(i for word in words for i in self.postings.get(word, []))
        scored = []
        for index in candidates:
            passage = self.passages[index]
            title_hits = words & self.title_terms[index]
            hits = words & self.frequencies[index].keys()
            record_terms = set(tokens(passage.record_id.replace("-", " ")))
            exact_record = bool(record_terms) and record_terms <= words
            contextual_lookup = exact_record and passage.category in self.manifest.get("exact_lookup_categories", [])
            if len(title_hits) / len(words) < 0.5 and len(hits) / len(words) < 0.55 and not contextual_lookup:
                continue
            # Lore results stay in descriptive records, never in unrelated spell mechanics.
            categories = self.manifest.get("agent_categories", {}).get(agent)
            if categories and passage.category not in categories:
                continue
            score = 0.0
            for word in words:
                frequency = self.frequencies[index].get(word, 0)
                inverse = math.log(1 + (len(self.passages) - len(self.postings.get(word, [])) + 0.5) / (len(self.postings.get(word, [])) + 0.5))
                denominator = frequency + 1.2 * (0.25 + 0.75 * self.lengths[index] / self.average_length)
                score += inverse * frequency * 2.2 / max(denominator, 0.01)
            score += 12 * len(title_hits)
            heading = set(tokens(passage.title))
            score += 12 * len(words & heading)
            clean = searchable
            names = [passage.title.split("—")[-1].strip(), *passage.aliases.split(" | ")]
            if any(re.search(r"(?<!\w)" + re.escape(normalized(name)) + r"(?!\w)", clean) for name in names if len(name) > 2):
                score += 35
            if exact_record:
                score += 35
            score += self.manifest.get("agent_boosts", {}).get(agent, {}).get(passage.category, 0)
            # Prefer actual localised source text when equivalent entries exist.
            if passage.language == "fr":
                score += 2.0
            if score >= 4:
                scored.append((score, index))
        results: list[dict[str, Any]] = []
        seen = set()
        threshold = max((score for score, _ in scored), default=0) * 0.72
        for score, index in sorted(scored, reverse=True):
            if score < threshold:
                continue
            passage = self.passages[index]
            key = (passage.category, passage.record_id, fingerprint(passage.title.split("—")[-1]))
            if key in seen:
                continue
            # Avoid showing the same record in both English and French.
            if any(result["category"] == passage.category and result["record_id"] == passage.record_id for result in results):
                continue
            seen.add(key)
            results.append({**passage.citation(self.manifest["id"], self.manifest["revision"]),
                            "score": round(score, 3), "record_id": passage.record_id})
            if len(results) == limit:
                break
        return results


class Catalog:
    def __init__(self, root=None, *, roots=None):
        self.root = Path(root) if root else Path(__file__).resolve().parents[3] / "knowledge/systems"
        self.bases: dict[str, tuple[Path, dict[str, Any]]] = {}
        self.indexes = {}
        self.lock = Lock()
        paths = [path for directory in (roots if roots is not None else [self.root])
                 for path in sorted(Path(directory).glob("*/manifest.json"))]
        for path in paths:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("schema_version") != 1 or not re.fullmatch(r"[a-z0-9-]{1,100}", data["id"]):
                raise ValueError("Invalid knowledge manifest")
            if data["id"] in self.bases:
                raise ValueError("Duplicate knowledge base identifier")
            self.bases[data["id"]] = (path.parent, data)

    def get(self, base_id):
        if base_id not in self.bases:
            raise ValueError("Base de connaissances inconnue")
        return self.bases[base_id][1]

    def default_id(self):
        preferred = [key for key, (_, data) in self.bases.items() if data.get("default", False)]
        if len(preferred) > 1:
            raise ValueError("Multiple default knowledge bases")
        if not self.bases:
            raise ValueError("No knowledge bases installed")
        return preferred[0] if preferred else next(iter(self.bases))

    def list(self):
        keys = ("id", "name", "system", "edition", "revision", "languages", "repository", "content_license", "attribution")
        default = self.default_id() if self.bases else None
        return [{**{key: data[key] for key in keys}, "records": sum(f["records"] for f in data["files"]),
                 "is_default": data["id"] == default, "coverage": data.get("coverage", {}),
                 "official_sources": data.get("official_sources", {})}
                for _, data in sorted(self.bases.values(), key=lambda item: (item[1]["id"] != default, item[1]["id"]))]

    def index(self, base_id):
        with self.lock:
            if base_id not in self.indexes:
                directory, manifest = self.bases[base_id]
                if len(self.indexes) >= 8:
                    self.indexes.pop(next(iter(self.indexes)))
                self.indexes[base_id] = Index(directory, manifest)
            return self.indexes[base_id]

    def search(self, base_id, query, *, agent="rules", limit=4):
        return self.index(base_id).search(query, agent=agent, limit=limit)

    def validate_citations(self, base_id, revision, citations):
        if self.get(base_id)["revision"] != revision:
            raise ValueError("Knowledge snapshot changed")
        index = self.index(base_id)
        for citation in citations:
            passage = index.by_id.get(citation["id"])
            if not passage or any(citation.get(key) != value for key, value in passage.citation(base_id, revision).items()):
                raise ValueError("Unverifiable knowledge citation")
