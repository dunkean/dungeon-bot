"""Presence model of the table pipeline: who is speaking, from per-phone levels (numpy only).

People P x phones M. Each person p has a row G[p, m] = expected level (dB) of p on phone m, relative to
p's best phone ("geometry"), with a confidence count per cell (in 20 ms frames, like
presence_prior_strength). Prior: owner phone 0 dB, other phones presence_prior_other_db; a person
without a phone gets a flat row (0 dB everywhere) until calibration / learning.

Absolute phone gains (mic sensitivity, OS gain, case...) differ by up to ~15 dB between phones and are
the same for everybody. CHOICE: the model keeps them apart as a per-phone offset c[m] (dB, mean 0)
estimated from data, and predicts the level of p on phone m as G[p, m] + c[m] (+ the speaker's own
loudness, a free scale per frame). c starts from the noise floors (diffuse room noise goes through the
same gain: noise[m] - median(noise), clipped to +-12 dB) and is then learned from the residuals of
confidently attributed tracks, weighted by how much the speaker's row is still a prior (a calibrated or
well learned row explains its own residuals, a prior row cannot, so its residuals are phone gain).
Calibration and learning store G = measured - c, so the effective matrix is what the phones measure.

Frame estimation, in linear power (spec: non-negative sparse fit with L1): observed power y[m]
(smoothed over presence_smoothing_frames, only usable phones: not lagging / muted / missing) is modelled
as noise[m] + sum_p s_p * A[p, m] with A = 10^((G + c) / 10), s_p >= 0. The noise floor is part of
the model (no clipped subtraction). The fit minimises the squared log-ratio sum_m log(y/yhat)^2 (the
per-phone dB error: a phone at -20 dB counts as much as the loudest one, which is where the information
is once every phone hears everybody) + an L1 penalty presence_l1 on each person's share of the power,
by projected Gauss-Newton on supports of 1, 2 and 3 people (all candidates vectorised, warm start by
IS-NMF multiplicative updates). An extra simultaneous speaker is kept only when it lowers the error by
max(0.3, OVERLAP_GAIN_PER_L1 * presence_l1), more while the rows are priors: the same knob
(presence_l1) removes phantom overlaps. A co-modulation test then vetoes overlaps whose two most
discriminating phones carry one envelope (constant level difference over the last 300 ms: one voice,
the geometry prior is just wrong), which also lets learning fix that prior.

Outputs per frame: active people (share = fraction of the modelled power the person explains on the
phone where they dominate most, >= presence_active_share, and best-phone SNR >= presence_min_snr_db),
and for every active person (or the anonymous key when speech has no active person) a posterior over
people + nobody: softmax(-error / TEMPERATURE) when each candidate alone replaces that person on top of
the other active speakers. Track posteriors are the mean of these frame posteriors.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import numpy as np

ANON = "__anon__"            # segmenter key of speech without an active person
TEMPERATURE = 0.5            # frame posterior softness (squared log-error units, nats^2)
MAX_DIVERGENCE = 8.0         # per phone (nats^2, ~12 dB): one odd phone (rustling, local noise) cannot dominate
OVERLAP_GAIN_PER_L1 = 10.0   # error gain required for an extra speaker = max(0.3, 10 * l1)
MAX_SIMULTANEOUS = 3
PHONE_GAIN_CLIP_DB = 12.0
PHONE_GAIN_NOISE_TRACKS = 3.0  # weight (in tracks) of the noise-floor estimate of the phone gain
PHONE_GAIN_RATE = 0.2
RELIABLE_SNR_DB = 3.0        # below: the measured level of a phone is only an upper bound
MAX_COUNT_FACTOR = 20        # confidence counts saturate at 20 x prior strength (keeps adapting)
MAX_ALPHA = 0.5
CALIBRATION_FACTOR = 4       # calibrated cells: confidence = prior strength x 4
GN_ITERS = 8                 # Gauss-Newton steps of the fit (k <= 3 coefficients: converges in a few)
IS_ITERS = 4                 # multiplicative warm-start steps
PAIR_POOL = 4                # pairs: best single + anyone, or two of the PAIR_POOL best singles
COMOD_FRAMES = 15            # co-modulation veto of phantom overlaps: last 300 ms of raw levels
COMOD_MIN_FRAMES = 8
COMOD_MIN_SNR_DB = 3.0
COMOD_MIN_MODULATION_DB = 2.0
COMOD_RATIO = 0.5            # std(level difference) < 0.5 x std(levels) -> one source
PROFILE_TEMPERATURE_DB = 3.0  # profile method: softmax(-mean squared dB distance / (2 T^2))


def log_error(y: np.ndarray, yhat: np.ndarray) -> np.ndarray:
    """Element-wise squared log-ratio (nats^2), capped at MAX_DIVERGENCE (one odd phone cannot dominate)."""
    r = np.log(np.asarray(y, dtype=np.float64) / np.asarray(yhat, dtype=np.float64))
    return np.minimum(r * r, MAX_DIVERGENCE)


def batch_fit(y: np.ndarray, base: np.ndarray, gains: np.ndarray, supports: np.ndarray, l1: float,
              iters: int = GN_ITERS) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Non-negative fit of y ~ base + sum_k s_k * gains[supports[q, k]] for every support q at once.

    Criterion: sum_m (log y_m - log yhat_m)^2 (errors in dB are what the phones measure; symmetric, so a
    single loud person cannot cheaply "overshoot" a phone that a second speaker fills) + the L1 term
    l1 * sum_k s_k * sum_m gains_km / yhat_m (the share of power person k explains: a person bringing
    less than ~l1 of the power is pushed to 0). Initialised with a few IS-NMF multiplicative updates,
    then projected (s >= 0) Gauss-Newton steps on the k <= 3 coefficients (Levenberg damping); phones
    whose error is capped do not pull the fit. Vectorised over supports:
    (Q, k) -> scales (Q, k), yhat (Q, M), error (Q,).
    """
    rows = gains[supports]                                    # (Q, k, M)
    k = supports.shape[1]
    base = np.broadcast_to(base, (supports.shape[0], len(y)))  # one base per support allowed
    excess = np.maximum(y - base, 0.0).sum(axis=1) + 1e-3 * base.sum(axis=1)
    scale = (excess / max(1, k))[:, None] / (rows.sum(axis=2) + 1e-30)
    for _ in range(IS_ITERS):  # IS-NMF warm start
        yhat = base + (scale[:, :, None] * rows).sum(axis=1)
        num = (rows * (y / (yhat * yhat))[:, None, :]).sum(axis=2)
        den = (rows * (1.0 / yhat)[:, None, :]).sum(axis=2) + 1e-30
        scale = scale * num / den
    log_y = np.log(y)
    for _ in range(iters):
        yhat = base + (scale[:, :, None] * rows).sum(axis=1)
        r = np.log(yhat) - log_y                               # (Q, M)
        w = (r * r < MAX_DIVERGENCE).astype(np.float64)       # capped phones: no gradient
        jac = rows / yhat[:, None, :]                          # d log yhat / d s  (Q, k, M)
        grad = (jac * (w * r)[:, None, :]).sum(axis=2) + 0.5 * l1 * jac.sum(axis=2)
        if k == 1:
            hess = (jac[:, 0, :] ** 2 * w).sum(axis=1) * (1.0 + 1e-3) + 1e-12
            step = grad / hess[:, None]
        else:
            wj = jac * w[:, None, :]
            hess = wj @ jac.transpose(0, 2, 1)                 # (Q, k, k)
            diag = np.einsum("qii->qi", hess)
            diag += 1e-3 * diag.mean(axis=1, keepdims=True) + 1e-12
            step = np.linalg.solve(hess, grad[:, :, None])[:, :, 0]
        scale = np.maximum(scale - step, 0.0)
    yhat = base + (scale[:, :, None] * rows).sum(axis=1)
    return scale, yhat, log_error(y, yhat).sum(axis=1)


def single_fits(y: np.ndarray, base: np.ndarray, gains: np.ndarray, iters: int = GN_ITERS) -> tuple[np.ndarray, np.ndarray]:
    """Each row of `gains` (K, M) alone on top of `base` (M,), no L1: best scale >= 0 and error (K,)."""
    gains = np.atleast_2d(gains)
    if gains.shape[0] == 0:
        return np.zeros(0), np.zeros(0)
    scale, _, error = batch_fit(y, base, gains, np.arange(gains.shape[0])[:, None], 0.0, iters)
    return scale[:, 0], error


def softmax_neg(values: np.ndarray, temperature: float = TEMPERATURE) -> np.ndarray:
    logits = -np.asarray(values, dtype=np.float64) / temperature
    logits -= logits.max()
    exp = np.exp(logits)
    return exp / exp.sum()


@dataclass
class FrameEstimate:
    speech: bool
    active: dict[str, dict[str | None, float]] = field(default_factory=dict)  # key -> posterior
    shares: dict[str, float] = field(default_factory=dict)
    snr_db: dict[str, float] = field(default_factory=dict)
    overlap_rejected: bool = False


class PresenceModel:
    def __init__(self, tuning: Any):
        self.tuning = tuning
        self.phones: list[str] = []
        self.owners: dict[str, str | None] = {}
        self.people: list[str] = []
        self._rows: dict[str, dict[str, list[float]]] = {}  # learned/calibrated cells: person -> phone -> [dB, count]
        self.calibrated: dict[str, set[str]] = {}
        self._gain_speech: dict[str, float] = {}
        self._gain_count: dict[str, float] = {}
        self._gain_noise: dict[str, float] = {}
        self._history = np.zeros((0, 0))
        self._hist_index = 0
        self._cache: tuple[np.ndarray, np.ndarray] | None = None
        self.frames = 0
        self.overlap_rejections = 0
        self.comodulation_vetoes = 0
        self.learned_tracks = 0
        self._last_noise: np.ndarray | None = None
        self._prof = np.full((100, 0), np.nan)
        self._prof_n = 0
        self._prof_gap = 0

    # -- structure -----------------------------------------------------------------------------------

    def _invalidate(self, *, history: bool = False) -> None:
        self._cache = None
        if history:
            self._history = np.full((25, len(self.phones)), np.nan)
            self._hist_index = 0

    def set_phones(self, owners: dict[str, str | None]) -> None:
        """Ordered phone columns with their owners (None = phone without owner: column only)."""
        if list(owners) != self.phones:
            self.phones = list(owners)
            self._invalidate(history=True)
        if owners != self.owners:
            self.owners = dict(owners)
            self._invalidate()
        for phone in self.phones:
            self._gain_speech.setdefault(phone, 0.0)
            self._gain_count.setdefault(phone, 0.0)
        for gone in [p for p in self._gain_speech if p not in owners]:
            self._gain_speech.pop(gone, None)
            self._gain_count.pop(gone, None)
            self._gain_noise.pop(gone, None)

    def set_people(self, people: Iterable[str]) -> None:
        people = list(dict.fromkeys(p for p in people if p))
        if people != self.people:
            self.people = people
            self._invalidate()

    def update_tuning(self, tuning: Any) -> None:
        if (tuning.presence_prior_other_db, tuning.presence_prior_strength) != (
                self.tuning.presence_prior_other_db, self.tuning.presence_prior_strength):
            self._invalidate()
        self.tuning = tuning

    # -- matrices ------------------------------------------------------------------------------------

    def _prior(self, person: str, phone: str) -> float:
        owned = [m for m, owner in self.owners.items() if owner == person]
        if not owned:
            return 0.0  # flat row: nothing known about where this person sits
        return 0.0 if phone in owned else float(self.tuning.presence_prior_other_db)

    def phone_gain_db(self) -> np.ndarray:
        values = []
        for phone in self.phones:
            n = self._gain_count.get(phone, 0.0)
            noise = self._gain_noise.get(phone)
            if noise is None:
                values.append(self._gain_speech.get(phone, 0.0) if n > 0 else 0.0)
            else:
                k = PHONE_GAIN_NOISE_TRACKS
                values.append((k * noise + n * self._gain_speech.get(phone, 0.0)) / (k + n))
        gains = np.array(values, dtype=np.float64)
        return gains - gains.mean() if len(gains) else gains

    def matrices(self) -> tuple[np.ndarray, np.ndarray]:
        """(geometry G dB (P, M), confidence counts (P, M))."""
        if self._cache is None:
            strength = float(self.tuning.presence_prior_strength)
            geometry = np.zeros((len(self.people), len(self.phones)))
            counts = np.full((len(self.people), len(self.phones)), strength)
            for i, person in enumerate(self.people):
                row = self._rows.get(person, {})
                for j, phone in enumerate(self.phones):
                    cell = row.get(phone)
                    if cell is None:
                        geometry[i, j] = self._prior(person, phone)
                    else:
                        geometry[i, j], counts[i, j] = cell
            self._cache = geometry, counts
        return self._cache

    def effective_db(self) -> np.ndarray:
        """Expected level of each person on each phone relative to their best phone (G + c, row max 0)."""
        geometry, _ = self.matrices()
        if not geometry.size:
            return geometry
        gain = self.phone_gain_db()[None, :]
        # calibrated rows are stored as MEASURED (phone gains included): adding today's gain estimate
        # (noise floors keep moving) would drift them away from what the phones actually report
        fixed = np.array([p in self.calibrated for p in self.people], dtype=bool)[:, None]
        eff = geometry + np.where(fixed, 0.0, gain)
        return eff - eff.max(axis=1, keepdims=True)

    def gains_linear(self) -> np.ndarray:
        return np.power(10.0, self.effective_db() / 10.0)

    def observe_noise(self, noise_db: dict[str, float]) -> None:
        """Noise floors (dB) of phones with a ready estimate: cold-start phone gain offsets."""
        known = {p: v for p, v in noise_db.items() if p in self.owners and np.isfinite(v)}
        if len(known) < 2:
            return
        median = float(np.median(list(known.values())))
        for phone, value in known.items():
            self._gain_noise[phone] = float(np.clip(value - median, -PHONE_GAIN_CLIP_DB, PHONE_GAIN_CLIP_DB))

    # -- frame estimation ----------------------------------------------------------------------------

    def _smooth(self, power: np.ndarray, mask: np.ndarray) -> np.ndarray:
        if self._history.shape != (25, len(self.phones)):
            self._invalidate(history=True)
        row = np.where(mask, power, np.nan)
        self._history[self._hist_index % 25] = row
        self._hist_index += 1
        k = max(1, min(25, int(self.tuning.presence_smoothing_frames), self._hist_index))
        idx = [(self._hist_index - 1 - i) % 25 for i in range(k)]
        recent = self._history[idx]
        with np.errstate(invalid="ignore"):
            count = np.isfinite(recent).sum(axis=0)
            total = np.nansum(recent, axis=0)
        smoothed = np.where(count > 0, total / np.maximum(count, 1), np.nan)
        return np.where(mask, smoothed, np.nan)

    def reset_smoothing(self) -> None:
        self._invalidate(history=True)

    def _comodulated(self, gains: np.ndarray, cols: np.ndarray, a: int, b: int) -> bool:
        """True when the recent frames look like ONE source on the two phones that best separate a and b.

        One voice reaches every phone with the same envelope: the level difference between two phones
        stays nearly constant while the levels follow the syllables. Two independent voices make that
        difference move as much as the levels. Raw (unsmoothed) 20 ms levels of the last COMOD_FRAMES
        frames, only frames where both phones are clearly above their floor; undecidable -> False.
        """
        if self._history.shape[1] != len(self.phones) or self._hist_index < COMOD_MIN_FRAMES:
            return False
        if self.tuning.presence_l1 <= 0:
            return False  # sparsity disabled: report every overlap the fit finds
        index = np.flatnonzero(cols)
        with np.errstate(divide="ignore", invalid="ignore"):
            ratio = np.log(gains[b] / gains[a])
        ja, jb = int(index[int(np.argmin(ratio))]), int(index[int(np.argmax(ratio))])
        if ja == jb:
            return False
        k = min(COMOD_FRAMES, self._hist_index, self._history.shape[0])
        rows = [(self._hist_index - 1 - i) % self._history.shape[0] for i in range(k)]
        recent = self._history[rows][:, [ja, jb]]
        floor = self._last_noise[[ja, jb]] if self._last_noise is not None else None
        with np.errstate(divide="ignore", invalid="ignore"):
            db = 10.0 * np.log10(recent)
        ok = np.isfinite(db).all(axis=1)
        if floor is not None:
            ok &= (db > 10.0 * np.log10(floor) + COMOD_MIN_SNR_DB).all(axis=1)
        if ok.sum() < COMOD_MIN_FRAMES:
            return False
        diff = db[ok, 1] - db[ok, 0]
        modulation = float(np.std(db[ok, 0]) + np.std(db[ok, 1])) / 2
        return modulation >= COMOD_MIN_MODULATION_DB and float(np.std(diff)) < COMOD_RATIO * modulation

    def _select(self, y: np.ndarray, n: np.ndarray, gains: np.ndarray, cols: np.ndarray, l1: float,
                s1: np.ndarray, j1: np.ndarray) -> dict[int, float]:
        """Support selection: best single person, then best pair, then pair + 1 (all candidates evaluated
        at once). An extra person is kept only when every coefficient stays > 0 and the error drops by
        `need`, which grows while that person's row is still a prior (cold start: a wrong prior leaves
        a residual that a phantom second speaker would "explain"): x3 at the prior, x1 well learned."""
        _, counts = self.matrices()
        strength = float(self.tuning.presence_prior_strength)
        doubt = np.clip(strength / np.maximum(counts[:, cols].mean(axis=1), 1.0), 0.0, 1.0)
        base_need = max(0.3, OVERLAP_GAIN_PER_L1 * l1)
        n_people = len(self.people)

        def need(new: np.ndarray) -> np.ndarray:
            return base_need * (1.0 + 2.0 * doubt[new])

        best = int(np.argmin(j1))
        coef = {best: float(s1[best] * (1.0 - l1))}
        if n_people < 2 or MAX_SIMULTANEOUS < 2 or j1[best] < base_need:
            return coef  # the best single person already explains the frame: no pair can gain `need`
        pool = [int(q) for q in np.argsort(j1, kind="stable")[:PAIR_POOL]]
        pairs = np.array(sorted({tuple(sorted((best, q))) for q in range(n_people) if q != best} |
                                {tuple(sorted((a, b))) for a in pool for b in pool if a < b}))
        s2, _, j2 = batch_fit(y, n, gains, pairs, l1)
        positive = (s2 > 1e-9).all(axis=1)
        other = np.where(pairs[:, 0] == best, pairs[:, 1], pairs[:, 0])
        # pairs containing the best single person need one gain; a pair replacing it needs both
        ok = positive & (pairs == best).any(axis=1) & (j1[best] - j2 >= need(other))
        ok |= positive & (j1[best] - j2 >= need(pairs).max(axis=1) + base_need)
        if not ok.any():
            if (positive & (j2 < j1[best] - 0.1)).any():
                self.overlap_rejections += 1
            return coef
        k = int(np.argmin(np.where(ok, j2, np.inf)))
        if self._comodulated(gains, cols, int(pairs[k][0]), int(pairs[k][1])):
            self.overlap_rejections += 1
            self.comodulation_vetoes += 1
            return coef
        coef = {int(p): float(v) for p, v in zip(pairs[k], s2[k], strict=True)}
        if n_people < 3 or MAX_SIMULTANEOUS < 3:
            return coef
        triples = np.array([[*coef, q] for q in range(n_people) if q not in coef])
        s3, _, j3 = batch_fit(y, n, gains, triples, l1)
        ok = (s3 > 1e-9).all(axis=1) & (float(j2[k]) - j3 >= need(triples[:, 2]))
        if ok.any():
            k3 = int(np.argmin(np.where(ok, j3, np.inf)))
            coef = {int(p): float(v) for p, v in zip(triples[k3], s3[k3], strict=True)}
        return coef

    def estimate(self, power: np.ndarray, noise: np.ndarray, mask: np.ndarray, speech: bool) -> FrameEstimate:
        """One 20 ms frame: power / noise linear (M,) in phone order, mask = usable phones (not lagging/muted)."""
        self.frames += 1
        smoothed = self._smooth(np.asarray(power, dtype=np.float64), np.asarray(mask, dtype=bool))
        self._last_noise = np.asarray(noise, dtype=np.float64)
        cols = np.asarray(mask, dtype=bool) & np.isfinite(smoothed) & np.isfinite(noise) & (np.asarray(noise) > 0)
        if not speech:
            return FrameEstimate(False)
        if not cols.any() or not self.people:
            return FrameEstimate(True, {ANON: {None: 1.0}})
        noise_c = np.asarray(noise, dtype=np.float64)[cols]
        scale = float(max(smoothed[cols].max(), noise_c.max()))
        y = np.maximum(smoothed[cols], 0.3 * noise_c) / scale   # dropouts below the floor are not evidence
        n = noise_c / scale
        gains = self.gains_linear()[:, cols]
        l1 = float(self.tuning.presence_l1)
        single_s, single_j = single_fits(y, n, gains)
        nobody_j = float(log_error(y, n).sum())
        coef = self._select(y, n, gains, cols, l1, single_s, single_j)
        s = np.zeros(len(self.people))
        for i, v in coef.items():
            s[i] = v
        yhat = n + s @ gains
        # share of person p = fraction of the modelled power p explains on the phone where p dominates
        # most (two people talking at once each dominate their own phone, a phantom dominates none)
        fractions = s[:, None] * gains / yhat[None, :]
        shares = fractions.max(axis=1)
        with np.errstate(divide="ignore"):
            snr = 10.0 * np.log10(np.maximum((s[:, None] * gains / n[None, :]).max(axis=1), 1e-12))
        estimate = FrameEstimate(True)
        estimate.shares = {self.people[i]: float(shares[i]) for i in coef if s[i] > 0}
        estimate.snr_db = {self.people[i]: float(snr[i]) for i in coef if s[i] > 0}
        candidates = [i for i in sorted(coef, key=lambda q: -shares[q])
                      if s[i] > 0 and shares[i] >= self.tuning.presence_active_share
                      and snr[i] >= self.tuning.presence_min_snr_db]
        estimate.overlap_rejected = len(coef) > len(candidates) > 0
        options = [*self.people, None]
        if not candidates:
            estimate.active[ANON] = dict(zip(options, softmax_neg(np.append(single_j, nobody_j)), strict=True))
            return estimate
        if len(candidates) == 1:
            posterior = softmax_neg(np.append(single_j, nobody_j))
            estimate.active[self.people[candidates[0]]] = dict(zip(options, posterior, strict=True))
            return estimate
        # posterior of the identity behind each contribution: every person (or nobody) in its place,
        # on top of the other active speakers (all candidates x people in one vectorised fit)
        n_people = len(self.people)
        bases = np.array([n + sum(s[q] * gains[q] for q in candidates if q != i) for i in candidates])
        supports = np.tile(np.arange(n_people), len(candidates))[:, None]
        _, _, j = batch_fit(y, np.repeat(bases, n_people, axis=0), gains, supports, 0.0)
        j = j.reshape(len(candidates), n_people)
        for c, i in enumerate(candidates):
            j_none = float(log_error(y, bases[c]).sum())
            estimate.active[self.people[i]] = dict(zip(options, softmax_neg(np.append(j[c], j_none)), strict=True))
        return estimate

    # -- learning / calibration ----------------------------------------------------------------------

    @staticmethod
    def measured(levels: dict[str, tuple[float, float]]) -> dict[str, tuple[float, bool]]:
        """{phone: (median level dB, median noise dB)} -> {phone: (speech level relative to max, reliable)}.

        The speech level is the power above the noise floor; a phone less than RELIABLE_SNR_DB above its
        floor only gives an upper bound.
        """
        out: dict[str, tuple[float, bool]] = {}
        for phone, (level, noise) in levels.items():
            if not (np.isfinite(level) and np.isfinite(noise)):
                continue
            power, floor = 10 ** (level / 10), 10 ** (noise / 10)
            excess = max(power - floor, 0.1 * floor)
            out[phone] = (10 * np.log10(excess), level - noise >= RELIABLE_SNR_DB)
        if not out:
            return out
        top = max(v for v, _ in out.values())
        return {phone: (value - top, ok) for phone, (value, ok) in out.items()}

    def learn(self, person: str, levels: dict[str, tuple[float, float]], frames: int,
              voice_confirmed: bool = False) -> bool:
        """Update a person's row (and the phone gains) from one confidently attributed track.

        Calibrated rows only move when the voiceprint confirmed the speaker (diarization and phone
        positioning complement each other: the voice says WHO when a phone was moved, the new levels
        then teach presence where that person now is) or when presence_learn_calibrated is on."""
        lr = float(self.tuning.presence_learning_rate)
        if person not in self.people or frames <= 0 or lr <= 0:
            return False
        if person in self.calibrated and not (voice_confirmed or getattr(self.tuning, "presence_learn_calibrated", False)):
            return False  # calibrated rows stay as measured (online learning drifted on its own errors)
        rel = {p: v for p, v in self.measured(levels).items() if p in self.phones}
        reliable = {p: v for p, (v, ok) in rel.items() if ok}
        if len(reliable) < 1 or (len(self.phones) > 1 and len(reliable) < 2 and len(rel) < 2):
            return False
        i = self.people.index(person)
        geometry, counts = self.matrices()
        calibrated = person in self.calibrated
        gain = np.zeros(len(self.phones)) if calibrated else self.phone_gain_db()
        strength = float(self.tuning.presence_prior_strength)
        eff = geometry[i] + gain
        ref_phone = max(reliable, key=reliable.get)
        j_ref = self.phones.index(ref_phone)
        model_rel = eff - eff[j_ref]   # model relative to the phone measured as loudest
        # 1) phone gains, from the part of the residual a prior row cannot explain. Only people owning a
        #    phone: a flat row (no phone) would turn the room geometry into phone gains.
        owns = any(owner == person for owner in self.owners.values())
        priorness = float(np.mean(strength / (strength + counts[i])))
        residuals = {p: reliable[p] - model_rel[self.phones.index(p)] for p in reliable}
        if owns and not calibrated and len(residuals) >= 2 and priorness > 0.05:
            mean = float(np.mean(list(residuals.values())))
            for phone, err in residuals.items():
                n = self._gain_count.get(phone, 0.0)
                rate = max(PHONE_GAIN_RATE, 1.0 / (n + 1.0)) * priorness
                current = self._gain_speech.get(phone, 0.0)
                target = float(np.clip(current + (err - mean), -PHONE_GAIN_CLIP_DB, PHONE_GAIN_CLIP_DB))
                self._gain_speech[phone] = current + rate * (target - current)
                self._gain_count[phone] = n + priorness
            gain = self.phone_gain_db()
        # 2) the row itself (calibrated rows: no gain term, see effective_db): geometry target = measured - phone gain (relative levels; censored cells)
        #    Count-weighted average while the cell is young, then an EMA: the count saturates at
        #    strength / learning_rate frames, so the rate per track never falls below
        #    ~frames * learning_rate / strength (presence_learning_rate = tracking speed).
        row = self._rows.setdefault(person, {})
        cap = min(MAX_COUNT_FACTOR * strength, strength / max(lr, 0.005))
        cap = max(cap, CALIBRATION_FACTOR * strength)
        ref_target = reliable[ref_phone] - gain[j_ref]
        ref_geometry = geometry[i, j_ref]
        for phone, (value, ok) in rel.items():
            j = self.phones.index(phone)
            target = value - gain[j] - ref_target + ref_geometry
            current = geometry[i, j]
            if not ok and current <= target:
                continue  # upper bound only, model already below it
            alpha = min(MAX_ALPHA, max(lr, frames / (counts[i, j] + frames)))
            row[phone] = [float(current + alpha * (target - current)), float(min(cap, counts[i, j] + frames))]
        for phone in self.phones:  # keep the unmeasured cells explicit so the row stays consistent
            if phone not in row:
                j = self.phones.index(phone)
                row[phone] = [float(geometry[i, j]), float(counts[i, j])]
        top = max(cell[0] for cell in row.values())
        for cell in row.values():
            cell[0] -= top
        self.learned_tracks += 1
        self._invalidate()
        return True

    def calibrate(self, person: str, levels: dict[str, tuple[float, float]], style: str | None = None) -> dict[str, float]:
        """Replace the person's row with measured values (confidence = prior x 4). Returns gains dB by phone."""
        rel = {p: v for p, v in self.measured(levels).items() if p in self.phones}
        if not rel:
            return {}
        if person not in self.people:
            self.people.append(person)
            self._invalidate()
        gain = np.zeros(len(self.phones))  # stored as measured (see effective_db)
        strength = float(self.tuning.presence_prior_strength)
        count = CALIBRATION_FACTOR * strength
        row: dict[str, list[float]] = {}
        for j, phone in enumerate(self.phones):
            if phone in rel:
                value, ok = rel[phone]
                geometry = value - gain[j]
                if not ok:  # upper bound: never above it, prior when the prior is already below
                    geometry = min(geometry, self._prior(person, phone) - 3.0)
                row[phone] = [float(geometry), float(count if ok else strength)]
            else:
                row[phone] = [float(self._prior(person, phone)), float(strength)]
        top = max(cell[0] for cell in row.values())
        for cell in row.values():
            cell[0] -= top
        self._rows[person] = row
        self.calibrated.setdefault(person, set()).add(style or "player")
        self._invalidate()
        return {phone: round(float(v), 1) for phone, (v, _) in rel.items()}

    def profile_posterior(self, levels: dict[str, tuple[float, float]], temperature_db: float = 3.0
                          ) -> dict[str, float]:
        """Utterance-level identity from the median level profile of a whole track (nearest row).

        {phone: (median level dB, median noise dB)} -> posterior over people. The profile (speech power
        above the floor, relative to its loudest phone) is compared to each person's expected row
        (effective_db, same reference: their loudest phone among the measured ones) by the RMS dB
        distance over reliable phones; softmax(-d^2 / (2 T^2)). Integrating over the whole track is
        much more robust than per-frame fits (one 20 ms frame is mostly syllable noise).
        """
        obs, dist = self.profile_distances(levels)
        return self.posterior_from_distances(dist, temperature_db)

    def profile_distances(self, levels: dict[str, tuple[float, float]]
                          ) -> tuple[dict[str, float], dict[str, float]]:
        """({reliable phone: speech dB relative to the loudest}, {person: RMS dB distance to their row})."""
        rel = {p: v for p, v in self.measured(levels).items() if p in self.phones}
        reliable = [p for p, (_, ok) in rel.items() if ok]
        if len(reliable) < 2 or not self.people:
            return {}, {}
        idx = [self.phones.index(p) for p in reliable]
        obs = np.array([rel[p][0] for p in reliable])
        obs = obs - obs.max()
        eff = self.effective_db()[:, idx]
        eff = eff - eff.max(axis=1, keepdims=True)
        dist = np.sqrt(((eff - obs[None, :]) ** 2).mean(axis=1))
        return ({p: float(v) for p, v in zip(reliable, obs, strict=True)},
                {person: float(d) for person, d in zip(self.people, dist, strict=True)})

    @staticmethod
    def posterior_from_distances(dist: dict[str, float], temperature_db: float = 3.0) -> dict[str, float]:
        if not dist:
            return {}
        people = list(dist)
        d = np.array([dist[k] for k in people])
        logits = -(d ** 2) / (2.0 * temperature_db ** 2)
        logits -= logits.max()
        post = np.exp(logits)
        post /= post.sum()
        return {person: float(p) for person, p in zip(people, post, strict=True)}

    def estimate_profile(self, power: np.ndarray, noise: np.ndarray, mask: np.ndarray, speech: bool,
                         window: int) -> FrameEstimate:
        """Profile method: median per-phone speech level over the last `window` speech frames, compared
        to each person's expected row (nearest profile). One speaker per frame; robust because a 20 ms
        frame is mostly syllable noise while a 0.3-1 s profile is mostly geometry.

        Speech level = power above the noise floor (dB), like calibration (`measured`). Frames are kept
        only while speech goes on; a silence longer than the window empties the history.
        """
        self.frames += 1
        power = np.asarray(power, dtype=np.float64)
        noise = np.asarray(noise, dtype=np.float64)
        mask = np.asarray(mask, dtype=bool) & np.isfinite(power) & np.isfinite(noise) & (noise > 0)
        if self._prof.shape[1] != len(self.phones):
            self._prof = np.full((100, len(self.phones)), np.nan)
            self._prof_n = 0
            self._prof_gap = 0
        if not speech:
            self._prof_gap += 1
            if self._prof_gap > window:
                self._prof_n = 0
            return FrameEstimate(False)
        self._prof_gap = 0
        with np.errstate(divide="ignore", invalid="ignore"):
            excess = 10.0 * np.log10(np.maximum(power - noise, 0.1 * noise))
            reliable = (power / noise) >= 10 ** (RELIABLE_SNR_DB / 10)
        row = np.where(mask & reliable, excess, np.nan)
        self._prof[self._prof_n % 100] = row
        self._prof_n += 1
        if not self.people or not mask.any():
            return FrameEstimate(True, {ANON: {None: 1.0}})
        k = max(1, min(int(window), self._prof_n, 100))
        recent = self._prof[[(self._prof_n - 1 - i) % 100 for i in range(k)]]
        count = np.isfinite(recent).sum(axis=0)
        cols = count >= max(1, k // 3)
        options = [*self.people, None]
        if cols.sum() < 2:
            if cols.sum() == 1 and len(self.phones) == 1:
                return FrameEstimate(True, {self.people[0]: {self.people[0]: 1.0}}) if len(self.people) == 1 \
                    else FrameEstimate(True, {ANON: {o: 1.0 / len(options) for o in options}})
            return FrameEstimate(True, {ANON: {o: 1.0 / len(options) for o in options}})
        with np.errstate(all="ignore"):
            prof = np.nanmedian(recent[:, cols], axis=0)
        prof = prof - prof.max()
        eff = self.effective_db()[:, cols]
        eff = eff - eff.max(axis=1, keepdims=True)
        dist2 = ((eff - prof[None, :]) ** 2).mean(axis=1)
        logits = -dist2 / (2.0 * PROFILE_TEMPERATURE_DB ** 2)
        logits -= logits.max()
        post = np.exp(logits)
        post /= post.sum()
        best = int(np.argmax(post))
        snr_best = float(np.nanmax(10.0 * np.log10(np.where(mask, power / noise, np.nan))))
        estimate = FrameEstimate(True)
        posterior = {**{p: float(v) for p, v in zip(self.people, post, strict=True)}, None: 0.0}
        if snr_best < self.tuning.presence_min_snr_db:
            estimate.active[ANON] = posterior
            return estimate
        person = self.people[best]
        estimate.active[person] = posterior
        estimate.shares = {person: float(post[best])}
        estimate.snr_db = {person: snr_best}
        return estimate

    def reset(self, person: str | None = None) -> None:
        """Back to the prior (one person, or everybody and the phone gains)."""
        if person is None:
            self._rows.clear()
            self.calibrated.clear()
            for phone in list(self._gain_speech):
                self._gain_speech[phone] = 0.0
                self._gain_count[phone] = 0.0
            self._gain_noise.clear()
        else:
            self._rows.pop(person, None)
            self.calibrated.pop(person, None)
        self._invalidate(history=True)

    def clear(self) -> None:
        self.reset()
        self.people, self.phones, self.owners = [], [], {}
        self._invalidate(history=True)

    def status(self) -> dict[str, Any]:
        _, counts = self.matrices()
        eff = self.effective_db()
        return {
            "people": list(self.people), "phones": list(self.phones),
            "matrix_db": [[round(float(v), 1) for v in row] for row in eff],
            "confidence": [[int(v) for v in row] for row in counts],
            "phone_gain_db": [round(float(v), 1) for v in self.phone_gain_db()],
            "learned_tracks": self.learned_tracks, "overlap_rejections": self.overlap_rejections,
            "comodulation_vetoes": self.comodulation_vetoes,
        }
