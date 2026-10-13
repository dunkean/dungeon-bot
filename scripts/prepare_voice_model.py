#!/usr/bin/env python3
"""Download the official WeSpeaker ONNX artifact from a fixed model revision.

The checksum is printed for configuration; the runtime rejects absent/mismatched hashes.
"""

import hashlib
import pathlib
import urllib.request

repo = "Wespeaker/wespeaker-ecapa-tdnn512-LM"
revision = "a2f3dcb1c8702caccc7a55ceb57f5e8d1842112b"
filename = "voxceleb_ECAPA512_LM.onnx"
target = pathlib.Path("models/ecapa.onnx")
target.parent.mkdir(parents=True, exist_ok=True)
if not target.exists():
    urllib.request.urlretrieve(f"https://huggingface.co/{repo}/resolve/{revision}/{filename}", target)
print("EMBEDDING_ONNX_PATH=" + str(target.resolve()))
print("EMBEDDING_SHA256=" + hashlib.sha256(target.read_bytes()).hexdigest())
