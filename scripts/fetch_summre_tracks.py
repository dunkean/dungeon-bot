"""Fetch SUMM-RE individual headset tracks (one per participant) for given meetings.

Reads only the small metadata columns of each remote parquet shard (HTTP range reads),
then downloads just the matching rows' audio. Output: <out>/<meeting>/<speaker>.wav (16 kHz mono)
"""
import argparse
import io
import json
import os
import sys

import fsspec
import pyarrow.parquet as pq
import soundfile as sf

BASE = "https://huggingface.co/datasets/linagora/SUMM-RE/resolve/main/data/{split}/{split}-{i:05d}-of-{n:05d}.parquet"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--split", default="test")
    ap.add_argument("--shards", type=int, default=28)
    ap.add_argument("--meetings", nargs="+", required=True)
    a = ap.parse_args()
    want = set(a.meetings)
    fs = fsspec.filesystem("https", block_size=4 << 20)
    found = {}
    for i in range(a.shards):
        url = BASE.format(split=a.split, i=i, n=a.shards)
        with fs.open(url) as fh:
            pf = pq.ParquetFile(fh)
            if i == 0:
                print("schema:", pf.schema_arrow.names, file=sys.stderr)
            ids = pf.read(columns=["meeting_id", "speaker_id"]).to_pylist()
            hits = [(r, x) for r, x in enumerate(ids) if x["meeting_id"] in want]
            if not hits:
                continue
            # map rows to row groups
            starts, acc = [], 0
            for g in range(pf.num_row_groups):
                starts.append(acc)
                acc += pf.metadata.row_group(g).num_rows
            for r, _ in hits:
                g = max(k for k, s in enumerate(starts) if s <= r)
                tbl = pf.read_row_group(g, columns=["meeting_id", "speaker_id", "audio", "segments", "transcript"])
                row = tbl.slice(r - starts[g], 1).to_pylist()[0]
                aud = row["audio"]
                data, sr = sf.read(io.BytesIO(aud["bytes"]), dtype="float32", always_2d=True)
                data = data.mean(axis=1)
                d = os.path.join(a.out, row["meeting_id"])
                os.makedirs(d, exist_ok=True)
                p = os.path.join(d, f"{row['speaker_id']}.wav")
                sf.write(p, data, sr, subtype="PCM_16")
                with open(os.path.join(d, f"{row['speaker_id']}.json"), "w", encoding="utf-8") as js:
                    json.dump({"segments": row["segments"], "transcript": row["transcript"]}, js, ensure_ascii=False)
                found.setdefault(row["meeting_id"], []).append(row["speaker_id"])
                print(json.dumps({"shard": i, "meeting": row["meeting_id"], "speaker": row["speaker_id"],
                                  "sr": sr, "min": round(len(data) / sr / 60, 1)}), flush=True)
        if all(m in found for m in want) and sum(len(v) for v in found.values()) >= 3 * len(want):
            # keep scanning one more shard in case a meeting straddles shards
            pass
    print(json.dumps({"done": found}))


if __name__ == "__main__":
    main()
