"""Identity of a track: voiceprint x presence posterior (the owner prior is already inside presence).

Decision = argmax over people + "nobody" of
    id_presence_weight * log P_presence(p) + id_voiceprint_weight * log P_voice(p)
P_voice = softmax(cosine / VOICE_TEMPERATURE) over the scored people plus a "none" option at
id_voiceprint_min_cosine; people without any voiceprint (and "nobody") share the "none" mass, so an
unknown voice favours the people we cannot score. A voiceprint alone (presence pointing elsewhere or
uninformative) is accepted only with cosine >= id_voiceprint_min_cosine and margin >=
id_voiceprint_margin over the second best voice. Confidence = normalised posterior of the winner.
References: consented profiles from the hello (model_id must equal embedding.model_id) and, when
id_session_styles, the session calibration voiceprints (memory only, purged on erase / revoke).
Vectors never leave this object and are never logged.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from ..adapters.voice import normalize
from .types import SpeakerCandidate

VOICE_TEMPERATURE = 0.05
EPS = 1e-6
PRESENCE_FLOOR = 0.15
MAX_STYLE_VECTORS = 6       # per person and style


@dataclass
class IdentityDecision:
    person_id: str | None
    confidence: float
    source: str                                   # presence | voiceprint | presence+voiceprint | owner | calibration
    speakers: list[SpeakerCandidate] = field(default_factory=list)
    voiceprint_person: str | None = None          # legacy-style match (min cosine + margin), for speaker.identified
    voice_score: float = 0.0
    voice_margin: float = 0.0
    embedded: bool = False


def _score(vector: np.ndarray, references: list[np.ndarray]) -> float | None:
    refs = [r for r in references if r.shape == vector.shape]
    if not refs:
        return None
    # mean of the two best references (within-person / device variability), as adapters.voice.match_speaker
    return float(np.mean(sorted(float(vector @ r) for r in refs)[-2:]))


class IdentityResolver:
    def __init__(self, tuning: Any, embedding: Any):
        self.tuning = tuning
        self.embedding = embedding
        self._consented: dict[str, list[np.ndarray]] = {}
        self._styles: dict[str, dict[str, list[np.ndarray]]] = {}
        self.embeddings = 0
        self.errors = 0

    @property
    def model_id(self) -> str | None:
        return getattr(self.embedding, "model_id", None)

    def update_tuning(self, tuning: Any) -> None:
        self.tuning = tuning

    # -- references ----------------------------------------------------------------------------------

    def set_candidates(self, candidates: list[dict]) -> None:
        """Consented hello candidates [{person_id, model_id, embeddings}]; other models are ignored."""
        refs: dict[str, list[np.ndarray]] = {}
        for candidate in candidates or []:
            person = candidate.get("person_id")
            if not person or candidate.get("model_id") != self.model_id:
                continue
            for vector in candidate.get("embeddings") or []:
                try:
                    refs.setdefault(str(person), []).append(normalize(vector))
                except ValueError:
                    continue
        self._consented = refs

    def add_style(self, person_id: str, style: str, vector: Any) -> bool:
        try:
            vec = normalize(vector)
        except ValueError:
            return False
        bucket = self._styles.setdefault(person_id, {}).setdefault(style or "player", [])
        bucket.append(vec)
        del bucket[:-MAX_STYLE_VECTORS]
        return True

    def has_voiceprint(self, person_id: str) -> bool:
        return bool(self._consented.get(person_id)) or (
            bool(self.tuning.id_session_styles) and any(self._styles.get(person_id, {}).values()))

    def styles(self, person_id: str) -> list[str]:
        return sorted(style for style, vectors in self._styles.get(person_id, {}).items() if vectors)

    def reset_styles(self, person_id: str | None = None) -> None:
        if person_id is None:
            self._styles.clear()
        else:
            self._styles.pop(person_id, None)

    def revoke(self, person_id: str) -> None:
        self._consented.pop(person_id, None)
        self._styles.pop(person_id, None)

    def clear(self) -> None:
        self._consented.clear()
        self._styles.clear()

    # -- embedding -----------------------------------------------------------------------------------

    async def embed(self, audio: np.ndarray) -> np.ndarray | None:
        if self.embedding is None or len(audio) == 0:
            return None
        try:
            vector = await asyncio.to_thread(self.embedding.extract, np.asarray(audio, dtype=np.float32))
            self.embeddings += 1
            return normalize(vector)
        except Exception:
            self.errors += 1
            return None

    def voice_scores(self, vector: np.ndarray | None) -> dict[str, float]:
        if vector is None:
            return {}
        scores: dict[str, float] = {}
        people = set(self._consented) | (set(self._styles) if self.tuning.id_session_styles else set())
        for person in people:
            refs = list(self._consented.get(person, []))
            best = _score(vector, refs) if refs else None
            if self.tuning.id_session_styles:
                for vectors in self._styles.get(person, {}).values():
                    s = _score(vector, vectors)
                    if s is not None and (best is None or s > best):
                        best = s
            if best is not None:
                scores[person] = best
        return scores

    # -- decision ------------------------------------------------------------------------------------

    def decide(self, presence: dict[str | None, float], vector: np.ndarray | None, people: list[str], *,
               presence_source: str = "presence") -> IdentityDecision:
        tuning = self.tuning
        options: list[str | None] = list(dict.fromkeys([*people, *(k for k in presence if k is not None)]))
        options.append(None)
        p_pres = np.array([max(float(presence.get(o, 0.0)), 0.0) for o in options])
        p_pres = p_pres / p_pres.sum() if p_pres.sum() > 0 else np.full(len(options), 1.0 / len(options))
        informative = float(p_pres.max()) > 1.5 / len(options)
        # presence is sometimes wrong: a floor lets a clear voiceprint (cosine ~0.2 above the "none"
        # level) overrule it, a borderline one cannot
        p_pres = (1.0 - PRESENCE_FLOOR) * p_pres + PRESENCE_FLOOR / len(options)
        scores = self.voice_scores(vector)
        ranked = sorted(scores.items(), key=lambda kv: -kv[1])
        best_voice, best_cos = (ranked[0] if ranked else (None, 0.0))
        second = ranked[1][1] if len(ranked) > 1 else 0.0
        margin = best_cos - second if ranked else 0.0
        voice_ok = best_voice is not None and best_cos >= tuning.id_voiceprint_min_cosine and \
            margin >= tuning.id_voiceprint_margin
        log_post = tuning.id_presence_weight * np.log(p_pres + EPS)
        if scores:
            scored = [o for o in options if o in scores]
            logits = np.array([scores[o] / VOICE_TEMPERATURE for o in scored] +
                              [tuning.id_voiceprint_min_cosine / VOICE_TEMPERATURE])
            logits -= logits.max()
            soft = np.exp(logits)
            soft /= soft.sum()
            voice = dict(zip(scored, soft[:-1], strict=True))
            unscored = [o for o in options if o not in scores]
            none_share = soft[-1] / max(1, len(unscored))
            p_voice = np.array([voice.get(o, none_share) if o in scores else none_share for o in options])
            log_post = log_post + tuning.id_voiceprint_weight * np.log(p_voice + EPS)
        post = np.exp(log_post - log_post.max())
        post /= post.sum()
        order = list(np.argsort(-post, kind="stable"))
        winner = options[order[0]]
        presence_top = options[int(np.argmax(p_pres))] if informative else None
        source = presence_source
        if scores and winner is not None and winner == best_voice:
            if winner == presence_top:
                source = f"{presence_source}+voiceprint" if presence_source == "presence" else presence_source
            elif not voice_ok:
                # the voiceprint pulled the decision alone without its margin: back to presence
                winner = presence_top
                source = presence_source
            else:
                source = "voiceprint"
        if winner is None and getattr(tuning, "id_always_attribute", True) and people:
            # no unknown speakers at a table (GM NPC voices / imitations are someone at the table): the
            # most likely person gets it, with its low confidence (curation and the GM can fix it)
            ranked_people = [i for i in order if options[i] is not None]
            if ranked_people:
                winner = options[ranked_people[0]]
        confidence = float(post[options.index(winner)]) if winner in options else 0.0
        speakers = []
        for i in order[:3]:
            person = options[i]
            label = source if person == winner else (
                "voiceprint" if person in scores and person == best_voice else presence_source)
            speakers.append(SpeakerCandidate(person, float(post[i]), label))
        return IdentityDecision(winner, confidence, source if winner is not None else presence_source, speakers,
                                best_voice if voice_ok else None, max(0.0, best_cos), margin, vector is not None)
