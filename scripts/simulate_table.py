#!/usr/bin/env python3
"""Simulate N phones lying on a game table, one per player, each hearing everybody.

Input: SUMM-RE individual headset tracks (one per participant, CC BY-SA 4.0) fetched by
scripts/fetch_summre_tracks.py, plus the meeting reference RTTM.

Acoustics (pyroomacoustics image-source model, real reverberation and propagation delays):
  * room ~5.5 x 4.5 x 2.6 m, RT60 0.45-0.65 s, table 0.76 m high in the middle;
  * players seated around the table, mouth ~1.15 m high, 0.45 m behind the table edge;
  * each player's phone lies on the table in front of him (or, in the "messy" scenario,
    sometimes shoved toward the centre / a neighbour, so the owner is NOT always closest);
  * players move: each speech turn is rendered from one of 3 head positions
    (upright, leaning in, leaning back / turned);
  * every phone has its own gain (different models / volumes), high-pass + mild top roll-off,
    a soft limiter, its own self-noise, plus a shared diffuse room noise; final int16 quantisation.

Clean sources: each headset track is gated to its owner's speech segments (headsets also
pick up neighbours) and normalised, then given a random vocal level (+-4 dB).

Output: <out>/<meeting>/<scenario>/phone_<speaker>.wav (16 kHz PCM16) + layout.json
Usage: python scripts/simulate_table.py ~/dbeval/tracks ~/dbeval/summre ~/dbeval/table \
         --meetings 007a_ECRH --scenarios nominal messy --seed 1
"""
from __future__ import annotations

import argparse
import json
from math import gcd
from pathlib import Path

import numpy as np
import pyroomacoustics as pra
import soundfile as sf
from scipy.signal import butter, oaconvolve, resample_poly, sosfilt

FS = 16000


def read_rttm(path: Path):
    turns = []
    for line in path.read_text().splitlines():
        p = line.split()
        if p and p[0] == "SPEAKER":
            s, d = float(p[3]), float(p[4])
            turns.append((s, s + d, p[7]))
    return sorted(turns)


def load_track(path: Path) -> np.ndarray:
    data, sr = sf.read(str(path), dtype="float32", always_2d=True)
    data = data.mean(axis=1)
    if sr != FS:
        g = gcd(sr, FS)
        data = resample_poly(data, FS // g, sr // g).astype(np.float32)
    return data


def gate(audio: np.ndarray, segments, pad=0.08, fade=0.02) -> np.ndarray:
    """Keep only the owner's speech segments (headset bleed of neighbours removed)."""
    mask = np.zeros(len(audio), dtype=np.float32)
    ramp = int(fade * FS)
    for s, e in segments:
        a, b = max(0, int((s - pad) * FS)), min(len(audio), int((e + pad) * FS))
        if b <= a:
            continue
        mask[a:b] = 1
    # smooth edges
    kernel = np.hanning(2 * ramp + 1).astype(np.float32)
    kernel /= kernel.sum()
    mask = np.convolve(mask, kernel, mode="same")
    return audio * mask


def active_rms(audio: np.ndarray) -> float:
    frames = audio[: len(audio) // 320 * 320].reshape(-1, 320)
    rms = np.sqrt((frames ** 2).mean(axis=1))
    loud = rms[rms > 1e-4]
    return float(np.sqrt((loud ** 2).mean())) if len(loud) else 1e-4


def seat_layout(n, rng, table=(1.8, 1.0), room=(5.5, 4.5, 2.6)):
    """Seats evenly around a rectangular table centred in the room. Returns seats & phones."""
    cx, cy = room[0] / 2, room[1] / 2
    tw, td = table
    perim = 2 * (tw + td)
    start = rng.uniform(0, perim)
    seats, normals = [], []
    for k in range(n):
        u = (start + k * perim / n) % perim
        if u < tw:
            edge, nrm = (cx - tw / 2 + u, cy - td / 2), (0, -1)
        elif u < tw + td:
            edge, nrm = (cx + tw / 2, cy - td / 2 + (u - tw)), (1, 0)
        elif u < 2 * tw + td:
            edge, nrm = (cx + tw / 2 - (u - tw - td), cy + td / 2), (0, 1)
        else:
            edge, nrm = (cx - tw / 2, cy + td / 2 - (u - 2 * tw - td)), (-1, 0)
        seats.append(np.array(edge))
        normals.append(np.array(nrm, dtype=float))
    return seats, normals, (cx, cy)


def scenario_geometry(n, scenario, rng):
    room_dim = [rng.uniform(5.0, 6.0), rng.uniform(4.0, 5.0), 2.6]
    seats, normals, (cx, cy) = seat_layout(n, rng, room=room_dim)
    mouths, phones, notes = [], [], []
    defaults = [seats[k] - normals[k] * rng.uniform(0.10, 0.30)
                + np.array([-normals[k][1], normals[k][0]]) * rng.uniform(-0.15, 0.15) for k in range(n)]
    for k in range(n):
        edge, nrm = seats[k], normals[k]
        tangent = np.array([-nrm[1], nrm[0]])
        mouth = edge + nrm * rng.uniform(0.25, 0.40) + tangent * rng.uniform(-0.1, 0.1)
        variants = [
            np.array([*mouth, rng.uniform(1.10, 1.20)]),                                # upright
            np.array([*(mouth - nrm * rng.uniform(0.15, 0.25)), rng.uniform(1.0, 1.1)]),  # leaning in
            np.array([*(mouth + nrm * 0.20 + tangent * rng.choice([-1, 1]) * 0.25),       # leaning back / turned
                      rng.uniform(1.15, 1.25)]),
        ]
        mouths.append(variants)
        phone = defaults[k]
        note = "in_front_of_owner"
        if scenario == "messy":
            roll = rng.uniform()
            if roll < 0.3:    # shoved toward the table centre
                phone = edge + (np.array([cx, cy]) - edge) * rng.uniform(0.7, 1.0)
                note = "table_centre"
            elif roll < 0.6:  # ends up in front of a neighbour (owner no longer closest)
                neighbour = (k + rng.choice([-1, 1])) % n
                phone = defaults[neighbour] + rng.normal(0, 0.08, 2)
                note = "near_neighbour"
        phones.append(np.array([*phone, 0.765]))
        notes.append(note)
    return room_dim, mouths, phones, notes


def device_chain(x: np.ndarray, gain_db: float, rng) -> np.ndarray:
    hp = butter(2, rng.uniform(90, 160), "highpass", fs=FS, output="sos")
    lp = butter(2, rng.uniform(6500, 7600), "lowpass", fs=FS, output="sos")
    y = sosfilt(lp, sosfilt(hp, x)) * 10 ** (gain_db / 20)
    y = np.tanh(1.5 * y) / 1.5          # soft limiter of cheap mic paths
    y += rng.normal(0, 10 ** (rng.uniform(-78, -70) / 20), len(y))  # self-noise
    return np.clip(np.round(y * 32767), -32768, 32767).astype(np.int16)


def simulate(tracks_dir: Path, rttm: Path, out_dir: Path, scenario: str, seed: int, minutes: float):
    rng = np.random.default_rng(seed)
    turns = read_rttm(rttm)
    speakers = sorted({t[2] for t in turns})
    n = len(speakers)
    room_dim, mouths, phones, notes = scenario_geometry(n, scenario, rng)
    rt60 = rng.uniform(0.45, 0.65)
    e_abs, max_order = pra.inverse_sabine(rt60, room_dim)

    # Clean, gated, levelled sources
    sources = {}
    length = None
    for spk in speakers:
        audio = load_track(tracks_dir / f"{spk}.wav")
        if minutes:
            audio = audio[: int(minutes * 60 * FS)]
        segs = [(s, e) for s, e, k in turns if k == spk]
        audio = gate(audio, segs)
        audio *= 10 ** (-26 / 20) / active_rms(audio) * 10 ** (rng.uniform(-4, 4) / 20)
        sources[spk] = audio.astype(np.float32)
        length = len(audio) if length is None else min(length, len(audio))
    # Each speech turn rendered from one of the 3 head positions
    variant_of_turn = {}
    for s, e, spk in turns:
        variant_of_turn[(s, e, spk)] = int(rng.choice(3, p=[0.55, 0.25, 0.20]))

    # RIRs: one room, all mouths positions x all phones
    room = pra.ShoeBox(room_dim, fs=FS, materials=pra.Material(e_abs), max_order=min(max_order, 17))
    for spk_i in range(n):
        for v in range(3):
            room.add_source(mouths[spk_i][v].tolist())
    room.add_microphone_array(np.array(phones).T)
    room.compute_rir()

    mixes = np.zeros((n, length), dtype=np.float64)
    for spk_i, spk in enumerate(speakers):
        src = sources[spk][:length]
        for v in range(3):
            mask = np.zeros(length, dtype=np.float32)
            for (s, e, k), vv in variant_of_turn.items():
                if k == spk and vv == v:
                    mask[int(max(0, s - 0.1) * FS): int(min(length / FS, e + 0.1) * FS)] = 1
            piece = src * mask
            if not piece.any():
                continue
            for m in range(n):
                rir = room.rir[m][spk_i * 3 + v]
                mixes[m] += oaconvolve(piece, rir)[:length]

    # Shared diffuse room noise (pink-ish), independent per phone but same level
    noise_db = rng.uniform(-60, -50)
    gains = rng.uniform(-9, 6, n) if scenario == "nominal" else rng.uniform(-12, 9, n)
    out = out_dir
    out.mkdir(parents=True, exist_ok=True)
    distances = {}
    for m, owner in enumerate(speakers):
        white = rng.normal(0, 1, length)
        pink = sosfilt(butter(1, 400, "lowpass", fs=FS, output="sos"), white)
        pink *= 10 ** (noise_db / 20) / max(1e-9, pink.std())
        pcm = device_chain(mixes[m] + pink, float(gains[m]), rng)
        sf.write(str(out / f"phone_{owner}.wav"), pcm, FS, subtype="PCM_16")
        distances[owner] = {spk: round(float(np.linalg.norm(phones[m] - mouths[i][0])), 2)
                            for i, spk in enumerate(speakers)}
    layout = {
        "scenario": scenario, "seed": seed, "room": [round(x, 2) for x in room_dim], "rt60": round(rt60, 2),
        "speakers": speakers, "phone_owner": speakers,
        "phone_note": dict(zip(speakers, notes, strict=False)),
        "phone_gain_db": {spk: round(float(g), 1) for spk, g in zip(speakers, gains, strict=False)},
        "distance_upright_m": distances,
        "owner_is_closest": {o: min(d, key=d.get) == o for o, d in distances.items()},
        "seconds": round(length / FS, 1),
    }
    (out / "layout.json").write_text(json.dumps(layout, indent=1))
    return layout


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("tracks", type=Path)
    ap.add_argument("rttm_dir", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--meetings", nargs="+", required=True)
    ap.add_argument("--scenarios", nargs="+", default=["nominal", "messy"])
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--minutes", type=float, default=0)
    a = ap.parse_args()
    for i, meeting in enumerate(a.meetings):
        for j, scenario in enumerate(a.scenarios):
            layout = simulate(a.tracks / meeting, a.rttm_dir / f"{meeting}.rttm",
                              a.out / meeting / scenario, scenario, a.seed * 100 + i * 10 + j, a.minutes)
            print(json.dumps({"meeting": meeting, **layout}), flush=True)


if __name__ == "__main__":
    main()
