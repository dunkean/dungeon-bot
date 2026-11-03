"""Presence model on synthetic gain matrices (numpy only, no audio)."""
import numpy as np
from dungeonbot_contracts.table_tuning import TableTuning
from dungeonbot_worker.table.presence import ANON, PresenceModel

PHONES = ["m0", "m1", "m2", "m3"]
PEOPLE = ["A", "B", "C", "D"]
# true geometry (dB relative to the person's best phone): owner phone 0 dB
GEOMETRY = np.array([[0, -8, -12, -10],
                     [-9, 0, -7, -13],
                     [-12, -8, 0, -6],
                     [-10, -13, -7, 0]], dtype=float)
PHONE_GAIN = np.array([3.0, -5.0, 0.0, 2.0])     # absolute mic gains, shared by everybody
NOISE_DB = np.array([-60.0, -62.0, -58.0, -61.0]) + PHONE_GAIN


class Table:
    def __init__(self, geometry=GEOMETRY, gain=PHONE_GAIN, noise_db=NOISE_DB, seed=0):
        self.geometry, self.gain, self.noise_db = np.array(geometry, float), np.array(gain, float), np.array(noise_db)
        self.rng = np.random.default_rng(seed)

    @property
    def noise(self):
        return 10 ** (self.noise_db / 10)

    def frame(self, sources, jitter_db=1.0):
        """sources: [(person index, level dB at their best phone)] -> observed linear power per phone."""
        power = self.noise.copy()
        for person, level in sources:
            power += 10 ** ((level + self.geometry[person] + self.gain) / 10)
        return power * 10 ** (self.rng.normal(0, jitter_db, len(power)) / 10)

    def levels(self, person, level=-30.0):
        """Median track levels as the engine gives them to learn()/calibrate(): {phone: (level, noise)}."""
        power = self.noise + 10 ** ((level + self.geometry[person] + self.gain) / 10)
        return {m: (float(10 * np.log10(power[j])), float(self.noise_db[j])) for j, m in enumerate(PHONES)}


def syllables(frames, rate, phase=0.0, peak=-30.0, depth=14.0):
    """Speech-like level envelope in dB (frames of 20 ms)."""
    t = np.arange(frames) * 0.02
    return peak - depth * (1 - np.abs(np.sin(np.pi * rate * t + phase)))


def model(people=PEOPLE, phones=PHONES, owners=None, **tuning):
    pm = PresenceModel(TableTuning(**{"presence_smoothing_frames": 1, **tuning}))
    pm.set_phones(owners if owners is not None else dict(zip(phones, people, strict=False)))
    pm.set_people(people)
    return pm


def calibrate_all(pm, table, people=PEOPLE):
    for i, person in enumerate(people):
        pm.calibrate(person, table.levels(i))


def run(pm, table, frames, sources_at, mask=None):
    mask = np.ones(len(PHONES), dtype=bool) if mask is None else np.asarray(mask)
    out = []
    for k in range(frames):
        estimate = pm.estimate(table.frame(sources_at(k)), table.noise, mask, True)
        out.append(estimate)
    return out


def top(posterior):
    return max(posterior, key=posterior.get)


def test_one_speaker_prior_only():
    table = Table()
    pm = model()
    pm.observe_noise(dict(zip(PHONES, NOISE_DB, strict=True)))
    env = syllables(100, 3.0)
    estimates = run(pm, table, 100, lambda k: [(0, env[k])])
    active = [set(e.active) for e in estimates]
    assert sum(a == {"A"} for a in active) >= 90
    assert all(top(e.active["A"]) == "A" for e in estimates if "A" in e.active)


def test_every_speaker_alone_after_calibration():
    table = Table()
    pm = model()
    calibrate_all(pm, table)
    for i, person in enumerate(PEOPLE):
        env = syllables(60, 2.5 + i * 0.3)
        estimates = run(pm, table, 60, lambda k, i=i, env=env: [(i, env[k])])
        assert sum(set(e.active) == {person} for e in estimates) >= 54, person
        posterior = np.mean([e.active[person][person] for e in estimates if person in e.active])
        assert posterior > 0.8


def test_two_simultaneous_far_apart_speakers():
    table = Table()
    pm = model()
    calibrate_all(pm, table)
    env_a, env_c = syllables(150, 3.1), syllables(150, 4.3, phase=1.0)
    estimates = run(pm, table, 150, lambda k: [(0, env_a[k]), (2, env_c[k])])
    both = sum({"A", "C"} <= set(e.active) for e in estimates[20:])
    assert both >= 0.6 * 130
    # the identity behind each contribution is right
    assert all(top(e.active["A"]) == "A" for e in estimates if "A" in e.active)
    assert all(top(e.active["C"]) == "C" for e in estimates if "C" in e.active)
    # nobody else is reported as speaking
    assert sum(bool(set(e.active) - {"A", "C"}) for e in estimates) <= 15


def test_sparsity_prevents_phantom_overlap_with_wrong_prior():
    # the prior assumes -9 dB everywhere: true geometry differs by several dB, one person talks
    table = Table()
    pm = model()
    pm.observe_noise(dict(zip(PHONES, NOISE_DB, strict=True)))
    env = syllables(150, 3.0)
    estimates = run(pm, table, 150, lambda k: [(1, env[k])])
    phantom = sum(len(e.active) > 1 for e in estimates[15:])
    assert phantom <= 0.1 * 135


def test_phone_pushed_away_then_learning_adapts():
    table = Table()
    pm = model(presence_learning_rate=0.05, presence_learn_calibrated=True)
    calibrate_all(pm, table)
    # A pushes their phone away: A is now closest to B's phone
    moved = GEOMETRY.copy()
    moved[0] = [-7, 0, -9, -12]
    table.geometry = moved
    env = syllables(60, 3.0)
    before = run(pm, table, 60, lambda k: [(0, env[k])])
    wrong_before = sum("A" not in e.active for e in before)
    for _ in range(25):
        assert pm.learn("A", table.levels(0), frames=100)
    learned = pm.effective_db()[0]
    truth = moved[0] + PHONE_GAIN
    truth -= truth.max()
    assert np.abs(learned - truth).max() < 2.5
    after = run(pm, table, 60, lambda k: [(0, env[k])])
    assert sum(set(e.active) == {"A"} for e in after) >= 50
    assert sum("A" not in e.active for e in after) < max(1, wrong_before)


def test_learning_rate_zero_freezes_the_model():
    table = Table()
    pm = model(presence_learning_rate=0.0)
    before = pm.effective_db().copy()
    assert not pm.learn("A", table.levels(0), frames=100)
    assert np.allclose(pm.effective_db(), before)


def test_lagging_phone_is_masked():
    table = Table()
    pm = model()
    calibrate_all(pm, table)
    env = syllables(80, 3.0)
    mask = np.array([True, True, False, True])   # C's own phone is lagging
    estimates = run(pm, table, 80, lambda k: [(2, env[k])], mask=mask)
    assert sum(set(e.active) == {"C"} for e in estimates) >= 64
    # a masked phone never contributes, even with absurd values
    pm.reset_smoothing()
    garbage = table.frame([(2, -30.0)])
    garbage[2] = 1e6
    estimate = pm.estimate(garbage, table.noise, mask, True)
    assert set(estimate.active) == {"C"}


def test_person_without_phone_flat_prior_then_calibration():
    people = [*PEOPLE, "E"]                      # E sits between m1 and m2, no phone
    geometry = np.vstack([GEOMETRY, [[-10, -2, 0, -9]]])
    table = Table(geometry=geometry)
    pm = model(people=people, owners=dict(zip(PHONES, PEOPLE, strict=True)))
    flat = pm.matrices()[0][4]
    assert np.allclose(flat, 0.0)                # nothing known yet
    calibrate_all(pm, table, PEOPLE)
    gains = pm.calibrate("E", table.levels(4), style="player")
    truth = geometry[4] + PHONE_GAIN               # what the phones measure: geometry + mic gains
    truth -= truth.max()
    assert gains["m2"] == 0.0
    assert np.abs(np.array([gains[m] for m in PHONES]) - truth).max() < 0.6
    assert pm.calibrated["E"] == {"player"}
    env = syllables(80, 3.0)
    estimates = run(pm, table, 80, lambda k: [(4, env[k])])
    assert sum(set(e.active) == {"E"} for e in estimates) >= 64


def test_calibration_row_replaces_prior_with_high_confidence():
    table = Table()
    pm = model(presence_prior_strength=50)
    gains = pm.calibrate("B", table.levels(1))
    truth = GEOMETRY[1] + PHONE_GAIN
    truth -= truth.max()
    assert np.abs(np.array([gains[m] for m in PHONES]) - truth).max() < 0.6
    assert np.abs(pm.effective_db()[1] - truth).max() < 0.6
    assert list(pm.matrices()[1][1]) == [200.0] * 4
    pm.reset("B")
    assert "B" not in pm.calibrated
    assert pm.matrices()[0][1][1] == 0.0


def test_phone_without_owner_and_single_phone():
    # a phone without owner is only a column
    pm = model(people=["A", "B"], owners={"m0": "A", "m1": None, "m2": "B"})
    assert pm.matrices()[0].shape == (2, 3)
    assert pm.matrices()[0][0][1] == -9.0
    # one single phone: every speaker looks alike, the owner wins, nothing crashes
    single = model(people=["A", "B"], owners={"m0": "A"})
    noise = np.array([1e-6])
    estimate = single.estimate(np.array([1e-3]), noise, np.array([True]), True)
    assert set(estimate.active) <= {"A", "B", ANON}
    assert estimate.active


def test_no_speech_and_all_masked():
    pm = model()
    table = Table()
    assert pm.estimate(table.frame([]), table.noise, np.ones(4, dtype=bool), False).active == {}
    estimate = pm.estimate(table.frame([(0, -30)]), table.noise, np.zeros(4, dtype=bool), True)
    assert set(estimate.active) == {ANON}
