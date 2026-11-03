"""SpeakerTrust: validated-utterance cache (two independent sources) and exemplar distances."""
from dungeonbot_contracts.table_tuning import TableTuning
from dungeonbot_worker.table.trust import SpeakerTrust


class Clock:
    t = 0.0

    def __call__(self):
        return self.t


def test_agreement_validates_and_exemplar_beats_stale_row():
    clock = Clock()
    trust = SpeakerTrust(TableTuning(trust_validate_count=2), clock)
    moved = {"pa": -12.0, "pb": 0.0, "pc": -6.0}          # Alice now closest to phone b
    assert trust.observe(person="alice", obs=moved, voice_person="alice", profile_person="alice") == "agree"
    assert not trust.is_validated("alice")
    trust.observe(person="alice", obs=moved, voice_person="alice", profile_person="alice")
    assert trust.is_validated("alice")
    row = {"alice": 9.0, "bob": 2.0}                     # rows still say: phone b = Bob
    d = trust.distances({"pa": -11.0, "pb": 0.0, "pc": -7.0}, row)
    assert d["alice"] < d["bob"]
    clock.t = 10_000                                      # exemplars expire after the horizon
    assert trust.distances(moved, row)["alice"] == 9.0


def test_single_source_never_validates_and_contradiction_marks_moved():
    trust = SpeakerTrust(TableTuning(trust_validate_count=2), Clock())
    obs = {"pa": 0.0, "pb": -8.0}
    for _ in range(5):
        assert trust.observe(person="bob", obs=obs, voice_person=None, profile_person="bob") == "profile_only"
    assert not trust.is_validated("bob") and trust.status() == {}
    trust.observe(person="bob", obs=obs, voice_person="bob", profile_person="bob")
    trust.observe(person="bob", obs=obs, voice_person="bob", profile_person="bob")
    assert trust.is_validated("bob")
    assert trust.observe(person="bob", obs=obs, voice_person="bob", profile_person="alice") == "moved"
    st = trust.status()["bob"]
    assert st["moved"] and not st["validated"] and st["streak"] == 0
    assert trust.distances(obs, {"bob": 1.0})["bob"] == 0.0     # exemplar still matches exactly
    assert trust.distances({"pa": -3.0, "pb": 0.0}, {"bob": 1.0})["bob"] > 1.0  # stale row penalised


def test_calibration_seeds_a_validated_exemplar_and_reset():
    trust = SpeakerTrust(TableTuning(trust_enabled=True), Clock())
    trust.observe(person="gm", obs={"pa": 0.0, "pb": -5.0}, voice_person=None, profile_person=None,
                  calibration=True)
    assert trust.is_validated("gm") and trust.status()["gm"]["exemplars"] == 1
    trust.reset("gm")
    assert trust.status() == {}
