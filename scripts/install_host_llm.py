"""Rootless Ollama installation from its official Linux archive.

Run via uv run --with zstandard==0.23.0 python scripts/install_host_llm.py.
The archive is extracted with Python's data filter, never as root.
"""
import os
import platform
import subprocess
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

import zstandard

root = Path(__file__).resolve().parents[1]
directory = root / "data/local-host"
runtime = directory / "runtime"
binary = runtime / "bin/ollama"
runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
if not binary.exists():
    arch = {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()]
    with urllib.request.urlopen(f"https://ollama.com/download/ollama-linux-{arch}.tar.zst", timeout=120) as response:
        with zstandard.ZstdDecompressor().stream_reader(response) as decompressed:
            with tarfile.open(fileobj=decompressed, mode="r|") as archive:
                archive.extractall(runtime, filter="data")
env = {**os.environ, "OLLAMA_HOST": "127.0.0.1:11434", "OLLAMA_MODELS": str(directory / "ollama-models"),
       "OLLAMA_NO_CLOUD": "1"}
process = None
try:
    try:
        urllib.request.urlopen("http://127.0.0.1:11434/api/version", timeout=2).close()
    except OSError:
        log = tempfile.TemporaryFile()
        process = subprocess.Popen([str(binary), "serve"], env=env, stdout=log, stderr=log)
        for _ in range(60):
            try:
                urllib.request.urlopen("http://127.0.0.1:11434/api/version", timeout=2).close()
                break
            except OSError:
                if process.poll() is not None:
                    raise RuntimeError("Ollama a quitté pendant sa préparation") from None
                time.sleep(1)
        else:
            raise RuntimeError("Ollama n’a pas démarré dans le délai prévu")
    subprocess.run([str(binary), "pull", "qwen3:4b"], env=env, check=True)
finally:
    if process:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
