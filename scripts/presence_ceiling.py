"""Ceiling check: can per-phone levels alone tell who is talking? (solo reference turns only, CPU only)."""
import json
import sys
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from eval_table import read_rttm, solo_segments  # noqa: E402

FS = 16000
base = Path.home() / "dbeval"


def read(p):
    with wave.open(str(p)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32)


def frame_db(x, hop=320):
    n = len(x) // hop
    e = (x[: n * hop].reshape(n, hop) ** 2).mean(1)
    return 10 * np.log10(e + 1e-3)


for meeting in sys.argv[1:]:
    for scen in ("nominal", "messy"):
        d = base / "table" / meeting / scen
        lay = json.loads((d / "layout.json").read_text())
        owners = [p.stem.split("_")[1] for p in sorted(d.glob("phone_*.wav"))]
        db = np.stack([frame_db(read(d / f"phone_{o}.wav")) for o in owners], 1)  # T x P
        turns = read_rttm(base / "summre" / f"{meeting}.rttm")
        solos = [t for t in solo_segments(turns, 1.0) if t[2] in owners]
        T = len(db)
        # per-turn profile: top-30% loudest frames (speech), median per phone, minus max (relative)
        prof, lab, half = [], [], []
        for s, e, k in solos:
            a, b = int(s * 50), min(int(e * 50), T)
            if b - a < 25:
                continue
            seg = db[a:b]
            loud = seg[seg.max(1) >= np.quantile(seg.max(1), 0.7)]
            v = np.median(loud, 0)
            prof.append(v - v.max())
            lab.append(k)
            half.append(s < 360)
        prof, lab, half = np.array(prof), np.array(lab), np.array(half)
        # calibration = later turns (>=360 s); test = first 6 min
        WIN = float(__import__("os").environ.get("WIN", "360"))
        CAL = float(__import__("os").environ.get("CAL", "1e9"))
        half = np.array([s < WIN for s, e, k in solos if min(int(e * 50), T) - int(s * 50) >= 25])
        starts = np.array([s for s, e, k in solos if min(int(e * 50), T) - int(s * 50) >= 25])
        durs = np.array([e - s for s, e, k in solos if min(int(e * 50), T) - int(s * 50) >= 25])
        cents = {}
        for k in owners:
            idx = [i for i in np.argsort(starts) if lab[i] == k and not half[i]]
            acc, use = 0.0, []
            for i in idx:
                if acc >= CAL:
                    break
                use.append(i)
                acc += durs[i]
            if use:
                w = durs[use]
                cents[k] = (prof[use] * w[:, None]).sum(0) / w.sum()
        test = half
        pred_nc = [min(cents, key=lambda k: np.sum((p - cents[k]) ** 2)) for p in prof[test]]
        pred_loud = [owners[int(np.argmax(p))] for p in prof[test]]
        acc_nc = np.mean(np.array(pred_nc) == lab[test])
        acc_loud = np.mean(np.array(pred_loud) == lab[test])
        # frame-level: sliding windows of W frames (20 ms) inside solo turns of the test window
        from numpy.lib.stride_tricks import sliding_window_view
        out = []
        for W in (5, 15, 25, 50):
            ok = tot = 0
            for (s, e, k), is_test in zip([t for t in solos if min(int(t[1] * 50), T) - int(t[0] * 50) >= 25], half,
                                          strict=False):
                if not is_test:
                    continue
                a, b = int(s * 50), min(int(e * 50), T)
                seg = db[a:b]
                if len(seg) < W:
                    continue
                win = sliding_window_view(seg, (W, seg.shape[1]))[:, 0]          # n x W x P
                loud = np.quantile(win.max(2), 0.5, axis=1)                        # n
                prof_w = np.median(win, axis=1)                                    # n x P (median dB)
                prof_w = prof_w - prof_w.max(1, keepdims=True)
                keys = list(cents)
                C_ = np.stack([cents[q] for q in keys])
                d = ((prof_w[:, None, :] - C_[None]) ** 2).mean(2)
                pred = np.array(keys)[d.argmin(1)]
                ok += (pred == k).sum()
                tot += len(pred)
            out.append(f"W{W}={ok / max(1, tot):.2f}")
        print("   frame-level", " ".join(out))
        print(f"{meeting} {scen}: solo turns test={test.sum()} nearest-centroid={acc_nc:.2f} loudest-phone={acc_loud:.2f} "
              f"notes={lay.get('phone_note')} gains={lay.get('phone_gain_db')}")
