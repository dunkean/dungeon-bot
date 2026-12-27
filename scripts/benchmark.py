#!/usr/bin/env python3
"""Replay annotated PCM over public VM WS; real inference is required by default.

Measures arrival at this client, not browser paint latency or real phone acoustics.
Default report omits transcript text. Synthetic/consented source choice is explicit.
"""
import argparse
import asyncio
import json
import os
import secrets
import ssl
import sys
import time
import wave
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import websockets

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packages/contracts"))
from benchmark_metrics import fusion_complete, latency_summary, text_errors  # noqa: E402
from dungeonbot_contracts.audio import AudioPacket, ClockSync  # noqa: E402


class Replay:
    def __init__(self, args):
        self.args = args
        self.origin = args.origin or args.url.rstrip("/")
        self.ssl_context = ssl.create_default_context(cafile=str(args.ca_file) if args.ca_file else None)
        self.http = httpx.AsyncClient(base_url=args.url.rstrip("/") + "/api/v1", headers={"Origin": self.origin}, timeout=60, trust_env=False, verify=self.ssl_context)
        self.events, self.controls, self.resources = [], [], []
        self.campaign_id = self.session_id = None
        self.started_epoch_ms = None
        self.active_audio = []
        self.tasks = []
        self.password = secrets.token_urlsafe(24)
        self.clock = None
        self.queue_samples = []
        self.send_lateness = []
        self.registered = False

    def stamp(self):
        if self.clock and self.clock.reliable:
            return self.clock.server_time(time.perf_counter() * 1000) - self.started_epoch_ms
        return None

    async def api(self, path, method="GET", body=None):
        headers = {"X-CSRF-Token": self.http.cookies["db_csrf"]} if self.http.cookies.get("db_csrf") else {}
        response = await self.http.request(method, path, json=body, headers=headers)
        if response.status_code >= 400:
            raise RuntimeError(f"API status {response.status_code}")
        return response.json() if response.status_code != 204 else None

    async def ticket(self, purpose, device_id=None):
        result = await self.api(f"/sessions/{self.session_id}/tickets", "POST", {"purpose": purpose, "device_id": device_id})
        parsed = urlparse(self.args.url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        return f"{scheme}://{parsed.netloc}/ws/v1/sessions/{self.session_id}/{purpose}?ticket={result['ticket']}"

    async def journal(self, through_seq):
        ledger, cursor = [], 0
        while cursor < through_seq:
            page = await self.api(f"/sessions/{self.session_id}/events?after_seq={cursor}&limit=1000")
            if not page or page[-1]["session_seq"] <= cursor:
                raise RuntimeError("Incomplete journal replay")
            ledger.extend(row for row in page if row["session_seq"] <= through_seq)
            cursor = page[-1]["session_seq"]
        return ledger

    async def event_reader(self):
        url = await self.ticket("events")
        async with websockets.connect(url, origin=self.origin, proxy=None, max_queue=100, **({"ssl": self.ssl_context} if url.startswith("wss://") else {})) as socket:
            async for raw in socket:
                event = json.loads(raw)
                if event.get("schema_version") == 1:
                    self.events.append({"client_session_ms": self.stamp(), "event": event})

    async def audio(self, device, pcm, cycle, start_gate):
        url = await self.ticket("audio", device)
        async with websockets.connect(url, origin=self.origin, proxy=None, max_queue=16, **({"ssl": self.ssl_context} if url.startswith("wss://") else {})) as socket:
            self.active_audio.append(socket)
            try:
                hello = json.loads(await socket.recv())
                if hello.get("type") != "hello":
                    raise RuntimeError("Missing audio handshake")
                reliable = False
                clock = ClockSync()
                for probe in range(8):
                    sent = time.perf_counter() * 1000
                    await socket.send(json.dumps({"type": "sync", "id": str(probe), "client_send": sent}))
                    answer = json.loads(await socket.recv())
                    if answer.get("type") != "sync":
                        raise RuntimeError("Invalid clock handshake")
                    received = time.perf_counter() * 1000
                    clock.observe(sent, answer["server_recv"], answer["server_send"], received)
                    await socket.send(json.dumps({"type": "sync_result", "id": str(probe), "client_recv": received}))
                    ack = json.loads(await socket.recv())
                    if ack.get("reliable"):
                        reliable = True
                        break
                if not reliable:
                    raise RuntimeError("Unreliable capture clock")
                if self.clock is None or clock.uncertainty_ms < self.clock.uncertainty_ms:
                    self.clock = clock
                self.ready_devices.add(device)
                await start_gate.wait()
                await socket.send(json.dumps({"type": "start", "client_time": time.perf_counter() * 1000, "sample_index": 0}))
                if json.loads(await socket.recv()).get("type") != "start_ack":
                    raise RuntimeError("Audio anchor rejected")

                async def controls():
                    async for raw in socket:
                        message = json.loads(raw)
                        if message.get("type") in {"gap", "flow_control", "error"}:
                            self.controls.append({"cycle": cycle, "stream_id": device, "type": message["type"], "reason": message.get("reason"), "client_session_ms": self.stamp()})
                        if "queue_depth" in message:
                            self.queue_samples.append({"stream_id": device, "frames": message["queue_depth"], "client_session_ms": self.stamp()})
                receiver = asyncio.create_task(controls())
                began = time.perf_counter()
                try:
                    for sample in range(0, len(pcm) // 2 - 319, 320):
                        deadline = began + (sample + 320) / 16000
                        await asyncio.sleep(max(0, deadline - time.perf_counter()))
                        self.send_lateness.append(max(0, (time.perf_counter() - deadline) * 1000))
                        stamp = sample / 16
                        if self.args.hole_duration_ms and device == self.devices[0] and self.args.hole_start_ms <= stamp < self.args.hole_start_ms + self.args.hole_duration_ms:
                            continue
                        await socket.send(AudioPacket(sample // 320, sample, pcm[sample * 2:(sample + 320) * 2]).encode())
                    await socket.send(json.dumps({"type": "close"}))
                    await socket.close()
                    await asyncio.wait_for(receiver, 5)
                finally:
                    receiver.cancel()
                    await asyncio.gather(receiver, return_exceptions=True)
            finally:
                self.active_audio.remove(socket)

    async def sample_resources(self):
        while True:
            try:
                status = await self.api("/health/gpu")
                entry = {"client_session_ms": self.stamp(), "worker_metrics": status.get("metrics"), "classification": status.get("classification")}
                entry["vm_metrics"] = status.get("vm_metrics")
                import shutil
                if shutil.which("nvidia-smi"):
                    process = await asyncio.create_subprocess_exec("nvidia-smi", "--query-gpu=index,utilization.gpu,memory.used,memory.total", "--format=csv,noheader,nounits", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
                    output, _ = await asyncio.wait_for(process.communicate(), 5)
                    if process.returncode == 0:
                        entry["gpu_host_shared"] = [[int(value.strip()) for value in row.split(",")] for row in output.decode().splitlines()]
                self.resources.append(entry)
            except (httpx.HTTPError, RuntimeError, TimeoutError, ValueError):
                self.resources.append({"resource_sample_unavailable": True})
            await asyncio.sleep(1)

    async def run(self):
        with wave.open(str(self.args.wav), "rb") as file:
            if (file.getnchannels(), file.getsampwidth(), file.getframerate()) != (1, 2, 16000):
                raise ValueError("WAV must be mono PCM16 16kHz")
            pcm = file.readframes(file.getnframes())
        if not 1 <= len(pcm) / 32000 <= 20:
            raise ValueError("Provide 1–20 seconds of speech")
        pcm += b"\0" * 32000
        await self.api("/auth/register", "POST", {"display_name": "Benchmark synthétique" if self.args.synthetic or self.args.synthetic_non_speech else "Benchmark consenti", "email": f"bench-{uuid4().hex}@example.org", "password": self.password})
        self.registered = True
        health = await self.api("/health/gpu")
        models = health.get("models", {})
        if not health.get("ready"):
            raise RuntimeError("GPU worker is not ready")
        demo = any("demo" in str(value).lower() or "mock" in str(value).lower() for value in models.values())
        if demo and self.args.backend != "demo":
            raise ValueError("Real benchmark refuses all demo/mock models")
        if self.args.backend == "demo" and not demo:
            raise ValueError("Demo benchmark requires explicitly mock models")
        campaign = await self.api("/campaigns", "POST", {"name": "Benchmark multi-mic"})
        self.campaign_id = campaign["id"]
        session = await self.api(f"/campaigns/{self.campaign_id}/sessions", "POST", {"title": "Replay contrôlé", "settings": {"retain_audio": False, "remote_llm_opt_in": False}})
        self.session_id = session["id"]
        if self.args.pipeline:
            await self.api(f"/sessions/{self.session_id}/table/tuning", "PUT", {"patch": {"pipeline_mode": self.args.pipeline}})
        tuning = (await self.api(f"/sessions/{self.session_id}/table/tuning"))["tuning"]
        transcribed = tuning["asr_streams"] if tuning["pipeline_mode"] == "table" else None
        state = await self.api(f"/sessions/{self.session_id}")
        await self.api("/consents", "POST", {"scope": "capture", "granted": True})
        self.devices = []
        for index in range(self.args.streams):
            device = await self.api(f"/sessions/{self.session_id}/devices", "POST", {"name": f"Replay {index}", "participant_ids": [state["own_participant_id"]]})
            self.devices.append(device["id"])
            await self.api(f"/sessions/{self.session_id}/devices/{device['id']}", "PATCH", {"status": "READY"})
        await self.api(f"/sessions/{self.session_id}/ready", "POST")
        started = await self.api(f"/sessions/{self.session_id}/start", "POST")
        started_at = datetime.fromisoformat(started["started_at"])
        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=UTC)
        self.started_epoch_ms = started_at.timestamp() * 1000
        self.tasks = [asyncio.create_task(self.event_reader()), asyncio.create_task(self.sample_resources())]
        self.cycles = []
        for cycle in range(self.args.repeats):
            gate = asyncio.Event()
            self.ready_devices = set()
            replay_tasks = [asyncio.create_task(self.audio(device, pcm, cycle, gate)) for device in self.devices]
            try:
                async with asyncio.timeout(30):
                    while len(self.ready_devices) != len(self.devices):
                        for task in replay_tasks:
                            if task.done():
                                task.result()
                        await asyncio.sleep(0.01)
                began = self.stamp()
                self.cycles.append({"cycle": cycle, "input_start_ms": began, "input_file_end_ms": began + len(pcm) / 32 - 1000})
                gate.set()
                await asyncio.wait_for(asyncio.gather(*replay_tasks), len(pcm) / 32000 + 40)
            finally:
                for task in replay_tasks:
                    task.cancel()
                await asyncio.gather(*replay_tasks, return_exceptions=True)
            async with asyncio.timeout(35):
                while True:
                    state = await self.api(f"/sessions/{self.session_id}")
                    if all(device["status"] == "DISCONNECTED" for device in state["devices"]):
                        break
                    await asyncio.sleep(0.1)
        await self.api(f"/sessions/{self.session_id}/stop", "POST")
        snapshot = await self.api(f"/sessions/{self.session_id}/snapshot", body=None)
        async with asyncio.timeout(5):
            while not self.events or self.events[-1]["event"]["session_seq"] < snapshot["session_seq"]:
                await asyncio.sleep(0.05)
        # REST ledger supplements any event-reader scheduling at shutdown.
        ledger = await self.journal(snapshot["session_seq"])
        seen = {entry["event"]["session_seq"] for entry in self.events}
        missed = len([row for row in ledger if row["session_seq"] not in seen])
        rows = snapshot["utterances"]
        final = [row for row in rows if row["status"] != "PARTIAL" and row["raw_text"] and not row["superseded_by"]]
        latencies = {kind: [] for kind in ("first_partial", "final_after_segment_end", "first_canonical_final_after_segment_end", "classification_after_segment_end", "speaker_decision_after_segment_end")}
        partial_seen = set()
        final_seen = set()
        traces = []
        for entry in self.events:
            event, arrival = entry["event"], entry["client_session_ms"]
            if arrival is None:
                continue
            utterance = event["payload"].get("utterance")
            kind = event["event_type"]
            if utterance:
                if kind == "utterance.partial" and utterance["utterance_id"] not in partial_seen:
                    latencies["first_partial"].append(arrival - utterance["start_ms"])
                    partial_seen.add(utterance["utterance_id"])
                if kind in {"utterance.final", "utterance.classification"}:
                    metric = "final_after_segment_end" if kind == "utterance.final" else "classification_after_segment_end"
                    latencies[metric].append(arrival - utterance["end_ms"])
                    if kind == "utterance.final" and utterance["utterance_id"] not in final_seen:
                        latencies["first_canonical_final_after_segment_end"].append(arrival - utterance["end_ms"])
                        final_seen.add(utterance["utterance_id"])
                traces.append({"event_type": kind, "session_seq": event["session_seq"], "utterance_id": utterance["utterance_id"], "start_ms": utterance["start_ms"], "end_ms": utterance["end_ms"], "client_session_ms": arrival, "source_count": len(utterance["sources"])})
            if kind in {"speaker.identified", "speaker.uncertain"}:
                latencies["speaker_decision_after_segment_end"].append(arrival - event["payload"].get("end_ms", arrival))
        reference = self.args.reference.read_text() if self.args.reference else None
        source = "synthetic_non_speech" if self.args.synthetic_non_speech else "synthetic_speech" if self.args.synthetic else "consented_recording"
        report = {"schema_version": 1, "source": source, "backend": self.args.backend,
                  "measurement_boundary": "public_VM_event_WS_client_not_browser_paint", "models": models,
                  "clock_uncertainty_ms": self.clock.uncertainty_ms,
                  "producer_lateness": latency_summary(self.send_lateness), "VM_queue_samples": self.queue_samples,
                  "pipeline": tuning["pipeline_mode"], "streams": self.args.streams, "repeats": self.args.repeats, "cycles": self.cycles,
                  "latencies": {name: latency_summary(values) for name, values in latencies.items()},
                  "canonical_final_utterances": len(final), "sources_per_final": [len(row["sources"]) for row in final],
                  "final_stream_coverage": len({source["stream_id"] for row in final for source in row["sources"]}),
                  "unknown_rate": sum(row["person_id"] is None for row in final) / len(final) if final else None,
                  "expected_duplicate_voice_turns": self.args.repeats, "extra_canonical_turns": max(0, len(final) - self.args.repeats),
                  "missing_canonical_turns": max(0, self.args.repeats - len(final)),
                  "speech_accuracy": [text_errors(reference, row["raw_text"]) for row in final] if reference else None,
                  "der": None, "jer": None, "human_speaker_accuracy": None,
                  "unmeasured_reason": "No diarization/person annotations in this single-voice replay",
                  "event_reader_missing_ledger_records": missed, "controls": self.controls, "resources": self.resources, "traces": traces}
        report["ledger_audio_gaps"] = [{"reason": event["payload"].get("reason", event["payload"].get("metadata", {}).get("reason")), "session_seq": event["session_seq"]} for event in ledger if event["event_type"] == "audio.gap"]
        if self.args.include_transcripts:
            report["utterances"] = rows
        report["outcome"] = "completed" if final else "no_final_transcript"
        self.args.report.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.args.report, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as file:
            json.dump(report, file, ensure_ascii=False, indent=2)
        print(json.dumps({key: report[key] for key in ("source", "backend", "pipeline", "streams", "repeats", "canonical_final_utterances", "sources_per_final", "latencies", "unknown_rate", "extra_canonical_turns", "missing_canonical_turns")}))
        if not final:
            raise RuntimeError("No final transcript observed; private report retained")
        if self.args.require_complete_fusion and not fusion_complete(report["sources_per_final"], self.args.repeats, self.args.streams, transcribed):
            raise RuntimeError("Incomplete expected duplicate fusion; private report retained")

    async def close(self):
        for socket in list(self.active_audio):
            await socket.close()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        try:
            if self.session_id:
                state = await self.api(f"/sessions/{self.session_id}")
                if state["status"] in {"LIVE", "PAUSED"}:
                    await self.api(f"/sessions/{self.session_id}/stop", "POST")
            if self.campaign_id:
                await self.api(f"/campaigns/{self.campaign_id}", "DELETE")
            if self.registered:
                await self.api("/me", "DELETE", {"confirmation": "SUPPRIMER", "password": self.password})
        except (RuntimeError, AttributeError, httpx.HTTPError):
            # Cleanup failure is explicit; no raw transcripts/tickets are printed.
            print("Benchmark cleanup incomplete; inspect dedicated test database", file=sys.stderr)
        await self.http.aclose()


async def main(args):
    replay = Replay(args)
    try:
        await replay.run()
    finally:
        await replay.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://localhost:5174")
    parser.add_argument("--origin")
    parser.add_argument("--ca-file", type=Path, help="Trusted custom CA for HTTPS/WSS; certificate verification stays enabled")
    parser.add_argument("--wav", type=Path, required=True)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--streams", type=int, choices=range(1, 13), default=3)
    parser.add_argument("--repeats", type=int, choices=range(1, 21), default=3)
    parser.add_argument("--backend", choices=["real", "demo"], default="real")
    parser.add_argument("--pipeline", choices=["table", "legacy"], help="Force the worker pipeline; default: the session tuning")
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--hole-start-ms", type=int, default=2000)
    parser.add_argument("--hole-duration-ms", type=int, default=0)
    parser.add_argument("--include-transcripts", action="store_true", help="Explicitly include private ASR predictions for gold evaluation")
    parser.add_argument("--require-complete-fusion", action="store_true", help="Fail unless one canonical turn per repeat retains the expected mics (legacy: all; table: asr_streams); use single-utterance fixture only")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--synthetic", action="store_true")
    source.add_argument("--synthetic-non-speech", action="store_true")
    source.add_argument("--consented-recording", action="store_true")
    try:
        asyncio.run(main(parser.parse_args()))
    except Exception as error:
        print("Benchmark failed: " + type(error).__name__, file=sys.stderr)
        if isinstance(error, RuntimeError) and str(error).startswith(("API status ", "No final transcript", "Incomplete expected", "Missing audio", "Invalid clock", "Audio anchor", "Unreliable capture", "GPU worker")):
            print(str(error), file=sys.stderr)
        raise SystemExit(1) from None
