#!/usr/bin/env python3
"""Real enrollment and identification through another person's shared microphone.

Creates two temporary accounts, removes them afterwards, writes no transcript,
embedding, credential or identifier to the report. This is an integration smoke,
not biometric calibration; repeated synthetic takes do not prove human accuracy.
"""
import argparse
import asyncio
import json
import os
import wave
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from benchmark import Replay


def read_pcm(path):
    with wave.open(str(path), "rb") as file:
        if (file.getnchannels(), file.getsampwidth(), file.getframerate()) != (1, 2, 16000):
            raise ValueError("WAV must be mono PCM16 16kHz")
        pcm = file.readframes(file.getnframes())
    if not 1 <= len(pcm) / 32000 <= 20:
        raise ValueError("Each WAV must contain 1–20 seconds")
    return pcm


async def register(replay, label):
    body = {
        "display_name": label, "email": f"voice-smoke-{uuid4().hex}@example.org", "password": replay.password,
    }
    response = await replay.http.post("/auth/register", json=body)
    if response.status_code == 429:
        delay = min(300, max(1, int(response.headers.get("Retry-After", "300"))))
        print("Registration rate limit reached; waiting for its stated window", flush=True)
        await asyncio.sleep(delay)
        response = await replay.http.post("/auth/register", json=body)
    if response.status_code != 201:
        raise RuntimeError(f"Registration status {response.status_code}")
    replay.registered = True
    return await replay.api("/me")


async def run(args):
    takes = [read_pcm(path) for path in args.takes]
    if not 1 <= len(takes) <= 6 or sum(map(len, takes)) > 60 * 32000:
        raise ValueError("Use 1–6 takes totalling at most 60 seconds")
    pcm = read_pcm(args.wav) + b"\0" * 32000
    options = SimpleNamespace(url=args.url, origin=args.origin, ca_file=args.ca_file, hole_duration_ms=0)
    speaker, owner = Replay(options), Replay(options)
    report = {"schema_version": 1, "source": args.source, "stage": "readiness",
              "human_accuracy": None, "calibration": False,
              "unique_take_files": len({path.resolve() for path in args.takes}),
              "captured_seconds": sum(map(len, takes)) / 32000}
    try:
        speaker_identity = await register(speaker, f"Voix {args.source}")
        owner_identity = await register(owner, "Propriétaire micro sans empreinte")
        health = await owner.api("/health/gpu")
        if not health.get("ready") or any("mock" in str(value).lower() or "demo" in str(value).lower() for value in health.get("models", {}).values()):
            raise RuntimeError("Ready real models required")
        report["models"] = health["models"]
        report["stage"] = "enrollment"
        assert speaker_identity["person"]["id"] != owner_identity["person"]["id"]
        await speaker.api("/consents", "POST", {"scope": "voiceprint", "granted": True})
        attempt = await speaker.api("/voice-profiles/enroll/start", "POST", {"keep_reference_audio": False})
        for take in takes:
            response = await speaker.http.post(f"/voice-profiles/enroll/{attempt['attempt_id']}/takes", content=take,
                                               headers={"X-CSRF-Token": speaker.http.cookies["db_csrf"], "Content-Type": "application/octet-stream"})
            if response.status_code != 200:
                raise RuntimeError(f"Take upload status {response.status_code}")
        profile = await speaker.api("/voice-profiles/enroll/complete", "POST", {"attempt_id": attempt["attempt_id"]})
        report["enrollment"] = {"model_id": profile["model_id"], "quality": profile["quality"],
                                "reference_audio_retained": profile["reference_audio_retained"]}
        profiles = await speaker.api("/voice-profiles/me")
        assert len(profiles) == 1 and not profiles[0]["samples"]
        assert await owner.api("/voice-profiles/me") == []
        report["stage"] = "personal_voice_test"
        tested = await speaker.http.post(f"/voice-profiles/{profile['id']}/test", content=pcm[:10 * 32000],
                                         headers={"X-CSRF-Token": speaker.http.cookies["db_csrf"], "Content-Type": "application/octet-stream"})
        if tested.status_code != 200:
            raise RuntimeError(f"Personal voice test status {tested.status_code}")
        report["personal_voice_test"] = tested.json()
        assert report["personal_voice_test"]["status"] == "matched"
        report["stage"] = "shared_microphone"
        campaign = await owner.api("/campaigns", "POST", {"name": "Smoke identité synthétique"})
        owner.campaign_id = campaign["id"]
        session = await owner.api(f"/campaigns/{owner.campaign_id}/sessions", "POST", {"title": "Autre propriétaire micro"})
        owner.session_id = session["id"]
        invite = await owner.api(f"/sessions/{owner.session_id}/invite", "POST", {})
        await speaker.api("/invitations/redeem", "POST", {"token": invite["token"], "display_name": "Voix test"})
        assert (await speaker.api("/me"))["person"]["id"] == speaker_identity["person"]["id"]
        for replay in (owner, speaker):
            await replay.api("/consents", "POST", {"scope": "capture", "granted": True})
        state = await owner.api(f"/sessions/{owner.session_id}")
        assert len(state["participants"]) == 2
        device = await owner.api(f"/sessions/{owner.session_id}/devices", "POST", {
            "name": "Micro autre compte", "participant_ids": [person["participant_id"] for person in state["participants"]],
        })
        owner.devices = [device["id"]]
        await owner.api(f"/sessions/{owner.session_id}/devices/{device['id']}", "PATCH", {"status": "READY"})
        await owner.api(f"/sessions/{owner.session_id}/ready", "POST")
        started = await owner.api(f"/sessions/{owner.session_id}/start", "POST")
        began = datetime.fromisoformat(started["started_at"])
        owner.started_epoch_ms = began.replace(tzinfo=UTC).timestamp() * 1000 if began.tzinfo is None else began.timestamp() * 1000
        gate = asyncio.Event()
        gate.set()
        owner.ready_devices = set()
        await asyncio.wait_for(owner.audio(device["id"], pcm, 0, gate), len(pcm) / 32000 + 35)
        async with asyncio.timeout(35):
            while True:
                state = await owner.api(f"/sessions/{owner.session_id}")
                if all(device["status"] == "DISCONNECTED" for device in state["devices"]):
                    break
                await asyncio.sleep(0.1)
        await owner.api(f"/sessions/{owner.session_id}/stop", "POST")
        snapshot = await owner.api(f"/sessions/{owner.session_id}/snapshot")
        final = [row for row in snapshot["utterances"] if row["status"] != "PARTIAL" and row["raw_text"] and not row["superseded_by"]]
        report["final_utterances"] = len(final)
        report["recognized_enrolled_speaker"] = bool(final) and all(row["person_id"] == speaker_identity["person"]["id"] for row in final)
        report["attributed_to_microphone_owner"] = any(row["person_id"] == owner_identity["person"]["id"] for row in final)
        report["sources_per_final"] = [len(row["sources"]) for row in final]
        ledger = await owner.journal(snapshot["session_seq"])
        report["audio_gap_count"] = sum(event["event_type"] == "audio.gap" for event in ledger)
        report["stage"] = "identification_checked"
        assert report["recognized_enrolled_speaker"] and not report["attributed_to_microphone_owner"], "Real profile recognition did not pass"
        report["outcome"] = "passed"
    except Exception as error:
        report["outcome"] = "failed"
        report["error_type"] = type(error).__name__
        raise
    finally:
        await owner.close()
        await speaker.close()
        args.report.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(args.report, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as file:
            json.dump(report, file, indent=2, ensure_ascii=False)
        print(f"Voice integration smoke: {report.get('outcome', 'failed')} ({report['stage']}); private metadata report written")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://localhost:5174")
    parser.add_argument("--origin")
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--source", choices=["synthetic", "consented_recording"], required=True)
    parser.add_argument("--takes", type=Path, nargs="+", required=True)
    parser.add_argument("--wav", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    asyncio.run(run(parser.parse_args()))
