"""Dynamic speaker trust: a cache of *validated* utterances per person (table pipeline).

Why: presence rows are averages; when a phone is pushed or a player leans back, the row is wrong until it is
relearned, and a single wrong row produces a run of wrong attributions. The idea: keep a confidence cache
and "hard validate" after a few identical results in a row. Counting identical results of ONE source would
validate its errors (a pushed phone is wrong the same way every time), so the cache only takes utterances
where two independent sources agree:

  - calibration utterances (the GM's start-of-game tour), and
  - voiceprint AND level profile designating the same person (each clear on its own).

Each validated utterance stores its level profile (speech dB above the floor, relative to its loudest phone,
reliable phones only). A new utterance is then compared to the person's row AND to that person's recent
validated profiles: the distance of a person is the smallest one (an exemplar = "this is how Alice sounded on
the phones 2 minutes ago"). That gives the position memory a fast track: one or two validated utterances
after a phone move are enough, without waiting for the row to drift.

Per-person state (exposed in status and in the archive):
  streak     consecutive validated utterances of that person not contradicted in between
  validated  streak >= trust_validate_count: the person's exemplars get the full weight
  moved      a clear voiceprint contradicted the level profile: the person's (stale) row is down-weighted
             until a new validated utterance arrives

Pure numpy, a few microseconds per decision (<= 7 people x 12 exemplars x 7 phones).
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field

import numpy as np

STALE_ROW_PENALTY_DB = 2.0     # added to the row distance of a "moved" person (RMS dB)


@dataclass
class _Person:
    exemplars: deque = field(default_factory=lambda: deque(maxlen=12))  # (t, {phone: rel dB})
    streak: int = 0
    validated: bool = False
    moved: bool = False
    agreements: int = 0
    contradictions: int = 0


class SpeakerTrust:
    def __init__(self, tuning, clock=time.monotonic):
        self.tuning = tuning
        self.clock = clock
        self.people: dict[str, _Person] = {}

    def reconfigure(self, tuning) -> None:
        self.tuning = tuning

    def reset(self, person: str | None = None) -> None:
        if person is None:
            self.people.clear()
        else:
            self.people.pop(person, None)

    def _p(self, person: str) -> _Person:
        state = self.people.get(person)
        if state is None:
            state = self.people[person] = _Person()
        return state

    # ------------------------------------------------------------------ scoring

    def _active_exemplars(self, person: str) -> list[dict[str, float]]:
        state = self.people.get(person)
        if state is None:
            return []
        horizon = float(getattr(self.tuning, "trust_horizon_s", 600.0))
        now = self.clock()
        return [prof for t, prof in state.exemplars if now - t <= horizon]

    @staticmethod
    def _distance(obs: dict[str, float], ref: dict[str, float]) -> float | None:
        common = [p for p in obs if p in ref]
        if len(common) < 2:
            return None
        a = np.array([obs[p] for p in common])
        b = np.array([ref[p] for p in common])
        a, b = a - a.max(), b - b.max()
        return float(np.sqrt(((a - b) ** 2).mean()))

    def distances(self, obs: dict[str, float], row_dist: dict[str, float]) -> dict[str, float]:
        """Per person: min(row distance [+ stale penalty when moved], best exemplar distance)."""
        out: dict[str, float] = {}
        for person in set(row_dist) | set(self.people):
            d_row = row_dist.get(person)
            state = self.people.get(person)
            if d_row is not None and state is not None and state.moved:
                d_row += STALE_ROW_PENALTY_DB
            best = d_row
            for prof in self._active_exemplars(person):
                d = self._distance(obs, prof)
                if d is not None and (best is None or d < best):
                    best = d
            if best is not None:
                out[person] = best
        return out

    # ------------------------------------------------------------------ learning

    def observe(self, *, person: str | None, obs: dict[str, float] | None, voice_person: str | None,
                profile_person: str | None, calibration: bool = False, overlap: bool = False) -> str:
        """Update the cache after a decision. Returns the outcome label (for traces / archive)."""
        if person is None or overlap:
            return "skip"
        if calibration:
            if obs and len(obs) >= 2:
                self._p(person).exemplars.append((self.clock(), dict(obs)))
            state = self._p(person)
            state.streak = max(state.streak, int(getattr(self.tuning, "trust_validate_count", 3)))
            state.validated, state.moved = True, False
            return "calibration"
        need = int(getattr(self.tuning, "trust_validate_count", 3))
        if voice_person is not None and profile_person is not None:
            if voice_person == profile_person == person:
                state = self._p(person)
                state.agreements += 1
                state.streak += 1
                state.moved = False
                if state.streak >= need:
                    state.validated = True
                if obs and len(obs) >= 2:
                    state.exemplars.append((self.clock(), dict(obs)))
                for other, st in self.people.items():   # someone else spoke: their streak is not broken,
                    if other != person and st.streak > need:  # but cap it so old streaks fade slowly
                        st.streak = need
                return "agree"
            if voice_person == person and profile_person != person:
                # clear voice, levels point elsewhere: this person probably moved (or a phone was pushed)
                state = self._p(person)
                state.contradictions += 1
                state.streak = 0
                state.validated = False
                state.moved = True
                return "moved"
            return "disagree"
        if voice_person is not None:
            return "voice_only"
        if profile_person is not None:
            return "profile_only"
        return "none"

    def is_validated(self, person: str | None) -> bool:
        state = self.people.get(person) if person else None
        return bool(state and state.validated)

    def status(self) -> dict:
        return {person: {"streak": st.streak, "validated": st.validated, "moved": st.moved,
                         "exemplars": len(self._active_exemplars(person)), "agreements": st.agreements,
                         "contradictions": st.contradictions}
                for person, st in self.people.items()}


__all__ = ["SpeakerTrust"]
