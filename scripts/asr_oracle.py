#!/usr/bin/env python3
"""ASR quality on table phones, isolated from VAD/diarization/fusion (local only, no LLM).

For each SUMM-RE reference segment (manual transcript with timings), the same time span is cut
from (a) the speaker's clean headset track and (b) the simulated phones (own phone, and the best
phone by local SNR), then transcribed with several faster-whisper settings. This tells how much
of the WER comes from the acoustics, from the decoder settings, and from the corpus itself
(very spontaneous speech: disfluencies, repetitions, truncated words).

Usage (repo root, GPU worker venv):
  services/gpu-worker/.venv/bin/python scripts/asr_oracle.py ~/dbeval/tracks ~/dbeval/table \
      --meetings 007a_ECRH 012c_EBPZ 013c_EAPD --minutes 6 --output out.json
"""
from __future__ import annotations

import argparse
import json
import re
import time
import unicodedata
import wave
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

FS = 16000
FILLERS = {"euh", "heu", "hum", "hm", "mh", "mhm", "bah", "ah", "oh", "hein", "pff", "ouf"}
# Spontaneous-speech words Whisper tends to drop; a "lenient" score ignores them too.
LENIENT = FILLERS | {"ben", "quoi", "bon", "enfin", "genre", "voilà", "donc", "alors", "là"}
NUMBERS = {"0": "zéro", "1": "un", "2": "deux", "3": "trois", "4": "quatre", "5": "cinq", "6": "six",
           "7": "sept", "8": "huit", "9": "neuf", "10": "dix", "11": "onze", "12": "douze", "15": "quinze",
           "20": "vingt", "30": "trente", "50": "cinquante", "100": "cent"}


def norm(text, drop=FILLERS):
    text = unicodedata.normalize("NFC", text.lower()).replace("_", " ").replace("’", "'")
    text = re.sub(r"[*#@\[\]{}()<>]", " ", text)
    text = re.sub(r"[^\w' -]", " ", text).replace("'", " ").replace("-", " ")
    words = [NUMBERS.get(w, w) for w in text.split()]
    return [w for w in words if w and w not in drop]


def align(ref, hyp):
    """Levenshtein with operation counts (S, D, I)."""
    n, m = len(ref), len(hyp)
    d = np.zeros((n + 1, m + 1), dtype=np.int32)
    d[:, 0] = np.arange(n + 1)
    d[0, :] = np.arange(m + 1)
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            d[i, j] = min(d[i - 1, j] + 1, d[i, j - 1] + 1, d[i - 1, j - 1] + (ref[i - 1] != hyp[j - 1]))
    i, j, ops = n, m, Counter()
    while i or j:
        if i and j and d[i, j] == d[i - 1, j - 1] + (ref[i - 1] != hyp[j - 1]):
            ops["S" if ref[i - 1] != hyp[j - 1] else "C"] += 1
            i, j = i - 1, j - 1
        elif i and d[i, j] == d[i - 1, j] + 1:
            ops["D"] += 1
            i -= 1
        else:
            ops["I"] += 1
            j -= 1
    return ops


def read_wav(path):
    with wave.open(str(path), "rb") as f:
        assert f.getframerate() == FS
        return np.frombuffer(f.readframes(f.getnframes()), dtype="<i2").astype(np.float32) / 32768


def read_headset(path):
    import soundfile as sf
    from scipy.signal import resample_poly

    x, sr = sf.read(str(path), dtype="float32", always_2d=False)
    if x.ndim > 1:
        x = x.mean(axis=1)
    if sr != FS:
        x = resample_poly(x, FS, sr).astype(np.float32)
    return x


def local_snr(x):
    a = np.abs(x)
    return 20 * np.log10(max(float(np.percentile(a, 80)), 1e-8) / max(float(np.percentile(a, 10)), 1e-6))


VARIANTS = {
    # name: (model, transcribe kwargs)
    "turbo_greedy": ("large-v3-turbo", dict(beam_size=1, temperature=0, condition_on_previous_text=False)),
    "turbo_beam5": ("large-v3-turbo", dict(beam_size=5, temperature=0, condition_on_previous_text=False)),
    "turbo_beam5_prompt": ("large-v3-turbo", dict(
        beam_size=5, temperature=0, condition_on_previous_text=False,
        initial_prompt="Euh, ben, alors, du coup, en fait, je sais pas, quoi. Ouais, voilà."))
    ,
    "large_v3_beam5": ("large-v3", dict(beam_size=5, temperature=0, condition_on_previous_text=False)),
}


def selection_study(a, items, model):
    """Which phone's hypothesis should represent a merged utterance? Transcribe every phone."""
    rows = []
    for it in items:
        cands = {}
        for name, x in it["phones_all"].items():
            segs, _ = model.transcribe(x, language="fr", vad_filter=False, beam_size=1, temperature=0,
                                       condition_on_previous_text=False)
            segs = list(segs)
            hyp = " ".join(s.text.strip() for s in segs)
            n = sum(len(s.text.split()) for s in segs) or 1
            logprob = sum(s.avg_logprob * len(s.text.split()) for s in segs) / n if segs else -9.0
            nospeech = max((s.no_speech_prob for s in segs), default=1.0)
            level = 10 * np.log10(float(np.mean(x.astype(np.float64) ** 2)) + 1e-12)
            ops = align(norm(it["ref"]), norm(hyp))
            cands[name] = {"ops": ops, "logprob": logprob, "nospeech": nospeech, "snr": local_snr(x),
                           "level": level, "words": len(norm(hyp)), "hyp": hyp}
        rows.append((it, cands))
    if a.cache:
        a.cache.write_text(json.dumps([{"meeting": it["meeting"], "scen": it["scen"], "speaker": it["speaker"],
                                        "ref": it["ref"], "cands": {k: {**v, "ops": dict(v["ops"])} for k, v in c.items()}}
                                       for it, c in rows], ensure_ascii=False))
    return score_rules(rows)


def consensus(c, weight_level=0.0, med=None, it=None):
    """Medoid hypothesis: the one most similar to the other phones' hypotheses (ROVER-lite)."""
    from difflib import SequenceMatcher

    names = list(c)
    toks = {k: norm(c[k]["hyp"]) for k in names}

    def sim(x, y):
        if not toks[x] and not toks[y]:
            return 1.0
        return SequenceMatcher(None, toks[x], toks[y], autojunk=False).ratio()

    def score(k):
        s = sum(sim(k, o) for o in names if o != k) / max(1, len(names) - 1)
        if weight_level and med is not None:
            s += weight_level * (c[k]["level"] - med[(it["meeting"], it["scen"], k)])
        return s

    return max(names, key=score)


def score_rules(rows):
    # Per-phone calibration: median level over all segments (gain + mean distance).
    rows = [(it, {k: {**v, "ops": Counter(v["ops"])} for k, v in c.items()}) for it, c in rows]
    med = defaultdict(list)
    for it, cands in rows:
        for name, c in cands.items():
            med[(it["meeting"], it["scen"], name)].append(c["level"])
    med = {k: float(np.median(v)) for k, v in med.items()}
    rules = {
        "own": lambda it, c: it["speaker"] if it["speaker"] in c else next(iter(c)),
        "max_snr": lambda it, c: max(c, key=lambda k: c[k]["snr"]),
        "max_level_raw": lambda it, c: max(c, key=lambda k: c[k]["level"]),
        "max_level_calibrated": lambda it, c: max(c, key=lambda k: c[k]["level"] - med[(it["meeting"], it["scen"], k)]),
        "max_logprob": lambda it, c: max(c, key=lambda k: c[k]["logprob"]),
        "logprob_plus_level": lambda it, c: max(c, key=lambda k: c[k]["logprob"] + 0.05 * (
            c[k]["level"] - med[(it["meeting"], it["scen"], k)])),
        "consensus": lambda it, c: consensus(c),
        "consensus_plus_level": lambda it, c: consensus(c, 0.01, med, it),
        "oracle": lambda it, c: min(c, key=lambda k: c[k]["ops"]["S"] + c[k]["ops"]["D"] + c[k]["ops"]["I"]),
    }
    out = {}
    for name, rule in rules.items():
        tot = Counter()
        for it, cands in rows:
            tot += cands[rule(it, cands)]["ops"]
        n = tot["C"] + tot["S"] + tot["D"]
        out[name] = round((tot["S"] + tot["D"] + tot["I"]) / max(1, n), 3)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("tracks", type=Path)
    ap.add_argument("table", type=Path)
    ap.add_argument("--meetings", nargs="+", required=True)
    ap.add_argument("--minutes", type=float, default=6)
    ap.add_argument("--variants", nargs="+", default=list(VARIANTS))
    ap.add_argument("--sources", nargs="+", default=["headset", "own_nominal", "best_nominal", "own_messy"])
    ap.add_argument("--min-words", type=int, default=3)
    ap.add_argument("--output", type=Path)
    ap.add_argument("--selection", action="store_true", help="only run the phone-selection study")
    ap.add_argument("--cache", type=Path, help="selection study: save/load per-phone hypotheses")
    a = ap.parse_args()

    from faster_whisper import WhisperModel

    # Collect segments once.
    items = []
    for meeting in a.meetings:
        heads, phones = {}, {}
        for js in sorted((a.tracks / meeting).glob("*.json")):
            spk = js.stem
            heads[spk] = read_headset(a.tracks / meeting / f"{spk}.wav")
        for scen in ("nominal", "messy"):
            d = a.table / meeting / scen
            phones[scen] = {p.stem.split("_", 1)[1]: read_wav(p) for p in d.glob("phone_*.wav")}
        for js in sorted((a.tracks / meeting).glob("*.json")):
            spk = js.stem
            for seg in json.loads(js.read_text())["segments"]:
                s, e = float(seg["start"]), float(seg["end"])
                if e > a.minutes * 60 or len(norm(seg["transcript"])) < a.min_words or e - s > 28:
                    continue
                lo, hi = int(max(0, s - 0.2) * FS), int((e + 0.2) * FS)
                src = {"headset": heads[spk][lo:hi]}
                for scen, ph in phones.items():
                    if spk in ph:
                        src[f"own_{scen}"] = ph[spk][lo:hi]
                    best = max(ph, key=lambda k: local_snr(ph[k][lo:hi]))
                    src[f"best_{scen}"] = ph[best][lo:hi]
                    src[f"best_{scen}_is_own"] = best == spk
                items.append({"meeting": meeting, "speaker": spk, "start": s, "ref": seg["transcript"], "src": src,
                              "scen": "nominal", "phones_all": {k: v[lo:hi] for k, v in phones["nominal"].items()}})
                items.append({"meeting": meeting, "speaker": spk, "start": s, "ref": seg["transcript"], "src": {},
                              "scen": "messy", "phones_all": {k: v[lo:hi] for k, v in phones["messy"].items()},
                              "selection_only": True})
    if a.selection and a.cache and a.cache.exists():
        rows = json.loads(a.cache.read_text())
        for scen in ("nominal", "messy"):
            sel = [(r, r["cands"]) for r in rows if r["scen"] == scen]
            print(json.dumps({"selection": scen, **score_rules(sel)}), flush=True)
        return
    if a.selection:
        model = WhisperModel("large-v3-turbo", device="cuda", compute_type="float16")
        for scen in ("nominal", "messy"):
            res = selection_study(a, [it for it in items if it["scen"] == scen], model)
            print(json.dumps({"selection": scen, **res}), flush=True)
        return
    items = [it for it in items if not it.get("selection_only")]
    print(json.dumps({"segments": len(items)}), flush=True)

    report = {"segments": len(items), "minutes": a.minutes, "results": {}, "examples": []}
    models = {}
    for vname in a.variants:
        model_name, kwargs = VARIANTS[vname]
        if model_name not in models:
            models.clear()
            models[model_name] = WhisperModel(model_name, device="cuda", compute_type="float16")
        model = models[model_name]
        for source in a.sources:
            strict, lenient = Counter(), Counter()
            audio_s = 0.0
            t0 = time.perf_counter()
            for k, it in enumerate(items):
                x = it["src"].get(source)
                if x is None or not len(x):
                    continue
                audio_s += len(x) / FS
                segs, _ = model.transcribe(x, language="fr", vad_filter=False, **kwargs)
                hyp = " ".join(s.text.strip() for s in segs)
                strict += align(norm(it["ref"]), norm(hyp))
                lenient += align(norm(it["ref"], LENIENT), norm(hyp, LENIENT))
                if vname == a.variants[0] and k % 25 == 0 and source in ("headset", "own_nominal"):
                    report["examples"].append({"source": source, "ref": it["ref"], "hyp": hyp})
            elapsed = time.perf_counter() - t0

            def rate(c):
                n = c["C"] + c["S"] + c["D"]
                return {"wer": round((c["S"] + c["D"] + c["I"]) / max(1, n), 3), "sub": round(c["S"] / max(1, n), 3),
                        "del": round(c["D"] / max(1, n), 3), "ins": round(c["I"] / max(1, n), 3), "ref_words": n}

            res = {"strict": rate(strict), "lenient": rate(lenient), "rtf": round(elapsed / max(1e-6, audio_s), 3)}
            if source.startswith("best_"):
                res["best_is_own_share"] = round(float(np.mean([it["src"].get(source + "_is_own", False) for it in items])), 3)
            report["results"][f"{vname}/{source}"] = res
            print(json.dumps({"variant": vname, "source": source, **res}, ensure_ascii=False), flush=True)
            if a.output:
                a.output.write_text(json.dumps(report, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
