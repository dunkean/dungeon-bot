"""Table pipeline API (workstream E): tuning, status/trace, calibration, voice questions, hello.

Written against tests/conftest.py FakeGPU (records control / table_status / transcribe calls).
"""
import base64
from types import SimpleNamespace
from uuid import uuid4

import httpx
from conftest import Browser, lobby, prepare, register
from dungeonbot import models as m
from dungeonbot.realtime import worker_hello
from dungeonbot_contracts.table_tuning import PRESETS, TableTuning

SECOND = 32000  # bytes of PCM16 16 kHz mono per second


def silence(seconds):
    return b"\0\0" * int(16000 * seconds)


async def second_account(app, gm, session_id, email="joueur@example.org", name="Joueur", character=None):
    """A registered player who joined through an invitation and granted the capture consent."""
    player = Browser(transport=httpx.ASGITransport(app=app), base_url="http://test")
    await register(player, email, name)
    invitation = (await gm.post(f"/api/v1/sessions/{session_id}/invite", json={})).json()
    joined = await player.post("/api/v1/invitations/redeem", json={
        "token": invitation["token"], "display_name": name, **({"character_name": character} if character else {})})
    assert joined.status_code == 200, joined.text
    assert (await player.post("/api/v1/consents", json={"scope": "capture", "granted": True})).status_code == 200
    return player


async def events_of(client, session_id, kind):
    rows = (await client.get(f"/api/v1/sessions/{session_id}/events")).json()
    return [row for row in rows if row["event_type"] == kind]


# --------------------------------------------------------------------------------------------------
# schema / tuning
# --------------------------------------------------------------------------------------------------
async def test_schema_route_matches_the_contract(client):
    await lobby(client)
    schema = (await client.get("/api/v1/table/tuning/schema")).json()
    keys = {field["key"] for group in schema["groups"] for field in group["fields"]}
    assert keys == set(TableTuning.model_fields)
    assert {preset["key"] for preset in schema["presets"]} == set(PRESETS)


async def test_tuning_get_put_preset_validation_and_persisted_diff(app, client):
    _, session_id = await lobby(client)
    base = f"/api/v1/sessions/{session_id}/table/tuning"
    first = (await client.get(base)).json()
    assert first["defaults_changed"] == [] and first["tuning"]["asr_streams"] == 2
    assert set(first["client"]) == {"capture_echo_cancellation", "capture_noise_suppression",
                                    "capture_auto_gain", "rag_voice_max_s", "archive_enabled", "archive_audio"}

    response = await client.put(base, json={"patch": {"seg_silence_ms": 400, "rag_voice_max_s": 20}})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["tuning"]["seg_silence_ms"] == 400 and body["reconnect"] is False and body["worker"] == "applied"
    assert (await client.get(base)).json()["defaults_changed"] == ["rag_voice_max_s", "seg_silence_ms"]
    # Only the diff against the defaults is persisted.
    async with app.state.db.sessions() as db:
        stored = (await db.get(m.Session, session_id)).settings_json["table_tuning"]
    assert stored == {"seg_silence_ms": 400, "rag_voice_max_s": 20}

    # Non-live ASR field: the connected worker decides; a model reload does not reconnect the mics.
    assert (await client.put(base, json={"patch": {"asr_beam_size": 3, "asr_compute_type": "int8_float16"}})
            ).json()["reconnect"] is False
    # A preset replaces everything, then the patch is applied on top.
    preset = (await client.put(base, json={"preset": "latence", "patch": {"cur_batch_max": 4}})).json()
    assert preset["tuning"]["asr_streams"] == 1 and preset["tuning"]["cur_batch_max"] == 4
    assert preset["tuning"]["seg_silence_ms"] == PRESETS["latence"]["values"]["seg_silence_ms"]
    assert preset["tuning"]["asr_compute_type"] == "float16"
    assert (await client.put(base, json={"preset": "equilibre"})).json()["tuning"] == TableTuning().model_dump()

    assert (await client.put(base, json={"patch": {"asr_beam_size": 99}})).status_code == 422
    assert (await client.put(base, json={"patch": {"does_not_exist": 1}})).status_code == 422
    assert (await client.put(base, json={"preset": "nope"})).status_code == 422
    assert (await client.put(base, json={"patch": {}, "extra": 1})).status_code == 422
    # A rejected change leaves the stored tuning untouched.
    assert (await client.get(base)).json()["defaults_changed"] == []


async def test_tuning_is_gm_only_and_phones_only_see_client_fields(app, client):
    _, session_id = await lobby(client)
    player = await second_account(app, client, session_id)
    base = f"/api/v1/sessions/{session_id}/table/tuning"
    try:
        assert (await player.get(base)).status_code == 403
        assert (await player.put(base, json={"patch": {"seg_silence_ms": 400}})).status_code == 403
        assert (await player.get(f"/api/v1/sessions/{session_id}/table/status")).status_code == 403
        assert (await player.get(f"/api/v1/sessions/{session_id}/table/trace")).status_code == 403
        assert (await player.post(f"/api/v1/sessions/{session_id}/table/calibration", json={"op": "start"})
                ).status_code == 403
        assert (await player.get("/api/v1/table/tuning/schema")).status_code == 200
        await client.put(base, json={"patch": {"capture_echo_cancellation": True, "seg_silence_ms": 400}})
        settings = (await player.get(f"/api/v1/sessions/{session_id}")).json()["settings"]
        assert settings["table_tuning_client"]["capture_echo_cancellation"] is True
        assert "table_tuning" not in settings and "seg_silence_ms" not in str(settings)
    finally:
        await player.aclose()
    stranger = Browser(transport=httpx.ASGITransport(app=app), base_url="http://test")
    try:
        await register(stranger, "intrus@example.org", "Intrus")
        assert (await stranger.get(f"/api/v1/sessions/{session_id}/table/tuning")).status_code == 404
    finally:
        await stranger.aclose()


async def test_tuning_push_to_the_worker_ledger_event_and_offline_modes(app, client):
    gpu = app.state.gpu
    _, session_id = await lobby(client)
    base = f"/api/v1/sessions/{session_id}/table/tuning"
    result = (await client.put(base, json={"patch": {"capture_noise_suppression": True, "asr_streams": 3}})).json()
    assert result["worker"] == "applied"
    push = next(call for call in gpu.controls if call.get("action") == "tuning")
    assert push["session_id"] == session_id and push["tuning"]["asr_streams"] == 3
    assert push["tuning"]["capture_noise_suppression"] is True

    event = (await events_of(client, session_id, "table.tuning"))[-1]["payload"]
    assert event["tuning"]["asr_streams"] == 3
    assert event["client"] == {"capture_echo_cancellation": False, "capture_noise_suppression": True,
                               "capture_auto_gain": False, "rag_voice_max_s": 15,
                               "archive_enabled": True, "archive_audio": True}

    # No change -> no new ledger event.
    count = len(await events_of(client, session_id, "table.tuning"))
    await client.put(base, json={"patch": {"asr_streams": 3}})
    assert len(await events_of(client, session_id, "table.tuning")) == count

    gpu.control_error = httpx.ConnectError("offline")
    offline = await client.put(base, json={"patch": {"asr_streams": 1}})
    assert offline.status_code == 200 and offline.json()["worker"] == "offline"
    assert (await client.get(base)).json()["tuning"]["asr_streams"] == 1  # still stored
    gpu.control_error = httpx.ReadTimeout("slow")
    assert (await client.put(base, json={"patch": {"asr_streams": 2}})).json()["worker"] == "error"
    gpu.control_error = None


async def test_tuning_is_editable_while_the_session_is_live(app, client):
    _, session_id = await lobby(client)
    await prepare(client, session_id)
    assert (await client.post(f"/api/v1/sessions/{session_id}/start")).status_code == 200
    assert (await client.patch(f"/api/v1/sessions/{session_id}", json={"title": "x"})).status_code == 409
    response = await client.put(f"/api/v1/sessions/{session_id}/table/tuning", json={"patch": {"seg_silence_ms": 450}})
    assert response.status_code == 200 and response.json()["worker"] == "applied"


async def test_tuning_survives_a_normal_session_patch(app, client):
    _, session_id = await lobby(client)
    await client.put(f"/api/v1/sessions/{session_id}/table/tuning", json={"patch": {"seg_silence_ms": 450}})
    assert (await client.patch(f"/api/v1/sessions/{session_id}", json={"settings": {"retain_audio": False}})
            ).status_code == 200
    assert (await client.get(f"/api/v1/sessions/{session_id}/table/tuning")).json()["tuning"]["seg_silence_ms"] == 450


async def test_worker_hello_carries_the_full_validated_tuning(app, client):
    _, session_id = await lobby(client)
    device_id = await prepare(client, session_id)
    ws = SimpleNamespace(app=app, headers={})
    hello = await worker_hello(ws, session_id, device_id, None)
    assert hello["tuning"] == TableTuning().model_dump()
    await client.put(f"/api/v1/sessions/{session_id}/table/tuning", json={"preset": "qualite"})
    hello = await worker_hello(ws, session_id, device_id, None)
    assert hello["tuning"]["asr_streams"] == 2 and hello["tuning"]["asr_beam_size"] == 5
    # A corrupted stored value can never reach the worker: the hello falls back to valid defaults.
    async with app.state.db.sessions() as db:
        session = await db.get(m.Session, session_id)
        session.settings_json = {**session.settings_json, "table_tuning": {"asr_beam_size": 999}}
        await db.commit()
    assert (await worker_hello(ws, session_id, device_id, None))["tuning"] == TableTuning().model_dump()


async def test_game_context_lobby_worker_push_hello_and_campaign_carry_over(app, client):
    gpu = app.state.gpu
    campaign_id, session_id = await lobby(client)
    base = f"/api/v1/sessions/{session_id}/table/context"
    assert (await client.get(base)).json() == {"context": "", "previous": ""}
    body = {"context": "PJ : Thorin (nain). PNJ : Gundren Rocherond.", "previous": "Ils ont fui Phandaline."}
    result = (await client.put(base, json=body)).json()
    assert result["context"] == body["context"] and result["worker"] in {"applied", "stored"}
    push = next(call for call in gpu.controls if call.get("action") == "context")
    assert push["session_id"] == session_id and "Gundren" in push["context"] and "Phandaline" in push["context"]
    device_id = await prepare(client, session_id)
    hello = await worker_hello(SimpleNamespace(app=app, headers={}), session_id, device_id, None)
    assert "Thorin" in hello["game_context"] and "séances précédentes" in hello["game_context"]
    # Campaign settings edits keep the lobby context; the next lobby starts from it.
    assert (await client.patch(f"/api/v1/campaigns/{campaign_id}", json={"settings": {"dictionary": ["Klarg"]}})
            ).status_code == 200
    new = (await client.post(f"/api/v1/campaigns/{campaign_id}/sessions", json={"title": "Séance 2"})).json()
    assert (await client.get(f"/api/v1/sessions/{new['id']}/table/context")).json() == body
    player = await second_account(app, client, session_id)
    try:
        assert (await player.get(base)).status_code == 403
        assert (await player.put(base, json=body)).status_code == 403
    finally:
        await player.aclose()
    gpu.control_error = httpx.ConnectError("offline")
    assert (await client.put(base, json={"context": "x"})).json()["worker"] == "offline"
    gpu.control_error = None


# --------------------------------------------------------------------------------------------------
# status / trace
# --------------------------------------------------------------------------------------------------
async def test_status_trace_offline_and_legacy(app, client):
    gpu = app.state.gpu
    _, session_id = await lobby(client)
    base = f"/api/v1/sessions/{session_id}/table"
    status = await client.get(base + "/status")
    assert status.status_code == 200 and status.json()["pipeline"] == "table"
    assert gpu.status_calls[-1] == {"session_id": session_id, "trace": False}

    trace = await client.get(base + "/trace")
    assert trace.status_code == 200 and trace.json()["trace"] == {"ticks": []}
    assert gpu.status_calls[-1]["trace"] is True
    assert "attachment" in trace.headers["content-disposition"] and ".json" in trace.headers["content-disposition"]

    gpu.status_error = httpx.ConnectError("offline")
    assert (await client.get(base + "/status")).status_code == 503
    request = httpx.Request("POST", "http://gpu/internal/table/status")
    gpu.status_error = httpx.HTTPStatusError("missing", request=request, response=httpx.Response(404, request=request))
    assert (await client.get(base + "/status")).status_code == 404
    await client.put(base + "/tuning", json={"preset": "secours"})
    legacy = await client.get(base + "/status")
    assert legacy.status_code == 200 and legacy.json()["pipeline"] == "legacy"
    gpu.status_error = None


async def test_local_host_receives_tuning_status_and_transcribe_rpcs(app, client):
    _, session_id = await lobby(client)
    token = (await client.post(f"/api/v1/sessions/{session_id}/local-host")).json()["pairing_url"].split("#")[1]
    assert (await client.post("/api/v1/local-host/claim", json={"pairing_token": token})).status_code == 200
    calls = []

    class Peer:
        closed = False
        last_seen = float("inf")
        health = {"ready": True, "mode": "demo"}

        async def rpc(self, operation, payload=None, timeout=40):
            calls.append((operation, payload))
            if operation == "table_status":
                return {"pipeline": "table", "session_id": payload["session_id"]}
            if operation == "transcribe":
                return {"text": "Comment fonctionne la concentration ?", "audio_s": 1.0}
            return {"applied": [], "reconnect": False}

    app.state.hosts.peers[session_id] = Peer()
    try:
        tuning = await client.put(f"/api/v1/sessions/{session_id}/table/tuning", json={"patch": {"seg_max_s": 9}})
        assert tuning.json()["worker"] == "applied"
        assert calls[-1][0] == "control" and calls[-1][1]["action"] == "tuning"
        assert calls[-1][1]["session_id"] == session_id and calls[-1][1]["tuning"]["seg_max_s"] == 9
        assert (await client.get(f"/api/v1/sessions/{session_id}/table/status")).json()["pipeline"] == "table"
        assert calls[-1] == ("table_status", {"session_id": session_id, "trace": False})
        question = await client.post(f"/api/v1/sessions/{session_id}/knowledge/voice-question",
                                     content=silence(1), headers={"Content-Type": "application/octet-stream"})
        assert question.status_code == 202, question.text
        operation, payload = calls[-1]
        assert operation == "transcribe" and payload["session_id"] == session_id
        assert len(base64.b64decode(payload["pcm"])) == SECOND
        assert app.state.gpu.transcribe_calls == []  # never sent to the server worker
    finally:
        app.state.hosts.peers.clear()
    offline = await client.get(f"/api/v1/sessions/{session_id}/table/status")
    assert offline.status_code == 503


# --------------------------------------------------------------------------------------------------
# calibration
# --------------------------------------------------------------------------------------------------
def worker_ops(gpu):
    return [call["calibration"] for call in gpu.controls if call.get("action") == "calibration"]


async def test_calibration_flow_plan_ops_results_and_ledger(app, client):
    gpu = app.state.gpu
    campaign_id, session_id = await lobby(client)
    player = await second_account(app, client, session_id, character="Arin")
    base = f"/api/v1/sessions/{session_id}/table/calibration"
    try:
        await prepare(client, session_id)
        # Idle state is readable by everybody; starting needs a LIVE session.
        assert (await player.get(base)).json()["active"] is False
        assert (await client.post(base, json={"op": "start"})).status_code == 409
        assert (await client.post(f"/api/v1/sessions/{session_id}/start")).status_code == 200
        assert (await client.post(base, json={"op": "next"})).status_code == 409  # nothing running yet

        started = await client.post(base, json={"op": "start"})
        assert started.status_code == 200, started.text
        state = started.json()
        # Players first (voice then character), the GM last (voice then NPC voices).
        assert [(s["name"], s["style"]) for s in state["steps"]] == [
            ("Joueur", "player"), ("Joueur", "character"), ("MJ", "player"), ("MJ", "npc")]
        assert state["active"] and state["index"] == 0 and state["seconds"] == 12
        assert state["steps"][0]["status"] == "active" and state["steps"][1]["status"] == "pending"
        assert state["prompt"].startswith("Présente-toi avec ta voix normale")
        first = worker_ops(gpu)[-1]
        assert first["op"] == "start_step" and first["style"] == "player" and first["person_id"] == state["steps"][0]["person_id"]
        assert (await player.get(base)).json()["steps"][0]["status"] == "active"  # phones see the instruction

        # next: end_step (result stored) then start_step on the following step.
        step_id = first["step_id"]
        gpu.calibration_results[step_id] = {"ok": False, "speech_s": 3.0, "reason": "Trop peu de parole"}
        state = (await client.post(base, json={"op": "next"})).json()
        ops = worker_ops(gpu)
        assert ops[-2] == {"op": "end_step", "step_id": step_id}
        assert ops[-1]["op"] == "start_step" and ops[-1]["style"] == "character"
        assert state["steps"][0]["status"] == "failed" and state["steps"][0]["result"]["reason"] == "Trop peu de parole"
        assert state["index"] == 1 and state["prompt"].startswith("Fais parler ton personnage")

        # retry: cancel + a new step id for the same step.
        state = (await client.post(base, json={"op": "retry"})).json()
        ops = worker_ops(gpu)
        assert ops[-2] == {"op": "cancel"} and ops[-1]["op"] == "start_step" and ops[-1]["step_id"] != ops[-3]["step_id"]
        assert state["index"] == 1 and state["steps"][1]["status"] == "active"

        # skip: the step is passed over, no end_step.
        state = (await client.post(base, json={"op": "skip"})).json()
        assert state["steps"][1]["status"] == "skipped" and state["index"] == 2
        assert worker_ops(gpu)[-1]["op"] == "start_step"

        state = (await client.post(base, json={"op": "next"})).json()
        done = state["steps"][2]
        assert done["status"] == "done" and done["result"]["ok"] is True
        assert done["result"]["voiceprint"] is True and done["result"]["gains_db"] == {"phone-1": 0.0, "phone-2": -9.0}
        assert state["index"] == 3 and state["prompt"].startswith("Fais deux ou trois voix de PNJ")

        # finish: closes the running step, remaining steps are skipped, the round ends.
        state = (await client.post(base, json={"op": "finish"})).json()
        assert state["active"] is False and state["steps"][3]["status"] == "done"
        assert (await client.post(base, json={"op": "next"})).status_code == 409

        # Every change was mirrored in the ledger for the phones.
        mirrored = await events_of(client, session_id, "table.calibration")
        assert len(mirrored) >= 6 and mirrored[-1]["payload"]["active"] is False
        assert {"active", "index", "steps", "seconds", "prompt"} <= set(mirrored[-1]["payload"])

        # A new round, then cancel: the worker window is cancelled and nothing stays active.
        assert (await client.post(base, json={"op": "start"})).json()["active"] is True
        cancelled = (await client.post(base, json={"op": "cancel"})).json()
        assert cancelled["active"] is False and worker_ops(gpu)[-1] == {"op": "cancel"}
        assert (await client.post(base, json={"op": "bogus"})).status_code == 422
    finally:
        await player.aclose()


async def test_calibration_styles_player_only_and_worker_offline(app, client):
    gpu = app.state.gpu
    _, session_id = await lobby(client)
    await prepare(client, session_id)
    assert (await client.post(f"/api/v1/sessions/{session_id}/start")).status_code == 200
    base = f"/api/v1/sessions/{session_id}/table"
    await client.put(base + "/tuning", json={"patch": {"cal_styles": "player", "cal_seconds_per_style": 8}})
    state = (await client.post(base + "/calibration", json={"op": "start"})).json()
    assert [(s["name"], s["style"]) for s in state["steps"]] == [("MJ", "player")] and state["seconds"] == 8
    await client.post(base + "/calibration", json={"op": "cancel"})
    gpu.control_error = httpx.ConnectError("offline")
    assert (await client.post(base + "/calibration", json={"op": "start"})).status_code == 503
    gpu.control_error = None
    assert (await client.get(base + "/calibration")).json()["active"] is False


# --------------------------------------------------------------------------------------------------
# voice question
# --------------------------------------------------------------------------------------------------
async def test_voice_question_transcribes_then_uses_the_question_path(app, client):
    gpu = app.state.gpu
    _, session_id = await lobby(client)  # lobby only: not LIVE
    url = f"/api/v1/sessions/{session_id}/knowledge/voice-question"
    headers = {"Content-Type": "application/octet-stream"}
    response = await client.post(url, content=silence(2), headers=headers)
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["question"] == "Comment fonctionne la concentration ?"
    assert body["jobs"] and body["jobs"][0]["status"] == "queued" and body["jobs"][0]["model_tier"] == "fast"
    assert body["jobs"][0]["visibility"] == "table" and body["jobs"][0]["question"] == body["question"]
    assert gpu.transcribe_calls == [{"bytes": 2 * SECOND, "session_id": session_id}]
    assert len((await client.get(f"/api/v1/sessions/{session_id}/knowledge")).json()["items"]) == 1

    smart = (await client.post(url + "?model=smart", content=silence(1), headers=headers)).json()
    assert smart["jobs"][0]["model_tier"] == "smart"
    private = await client.post(url + "?private=true", content=silence(1), headers=headers)
    assert private.status_code == 202 and private.json()["jobs"][0]["visibility"] == "private"
    # The default tier comes from the session tuning (rag_voice_tier).
    await client.put(f"/api/v1/sessions/{session_id}/table/tuning", json={"patch": {"rag_voice_tier": "smart"}})
    assert (await client.post(url, content=silence(1), headers=headers)).json()["jobs"][0]["model_tier"] == "smart"


async def test_voice_question_validation_and_errors(app, client):
    gpu = app.state.gpu
    _, session_id = await lobby(client)
    url = f"/api/v1/sessions/{session_id}/knowledge/voice-question"
    headers = {"Content-Type": "application/octet-stream"}
    assert (await client.post(url, content=silence(0.1), headers=headers)).status_code == 422  # < 0.3 s
    assert (await client.post(url, content=b"\0\0\0", headers=headers)).status_code == 422  # odd length
    assert (await client.post(url, content=silence(16), headers=headers)).status_code == 413  # > rag_voice_max_s
    await client.put(f"/api/v1/sessions/{session_id}/table/tuning", json={"patch": {"rag_voice_max_s": 20}})
    assert (await client.post(url, content=silence(16), headers=headers)).status_code == 202
    assert gpu.transcribe_calls[-1]["bytes"] == 16 * SECOND

    gpu.transcript = "   "
    inaudible = await client.post(url, content=silence(1), headers=headers)
    assert inaudible.status_code == 422 and inaudible.json()["detail"] == "Question inaudible"
    gpu.transcript = "Comment fonctionne la concentration ?"

    async def offline(pcm, session_id=None):
        raise httpx.ConnectError("offline")

    gpu.transcribe = offline
    try:
        assert (await client.post(url, content=silence(1), headers=headers)).status_code == 503
    finally:
        del gpu.transcribe
    async with Browser(transport=httpx.ASGITransport(app=app), base_url="http://test") as stranger:
        await register(stranger, "intrus@example.org", "Intrus")
        assert (await stranger.post(url, content=silence(1), headers=headers)).status_code == 404


async def test_voice_question_is_open_to_players(app, client):
    _, session_id = await lobby(client)
    player = await second_account(app, client, session_id)
    try:
        response = await player.post(f"/api/v1/sessions/{session_id}/knowledge/voice-question", content=silence(1),
                                     headers={"Content-Type": "application/octet-stream"})
        assert response.status_code == 202, response.text
    finally:
        await player.aclose()


# --------------------------------------------------------------------------------------------------
# projection of curation metadata and speaker changes
# --------------------------------------------------------------------------------------------------
async def test_curation_metadata_speaker_change_and_discard_reach_the_projection(app, client):
    _, session_id = await lobby(client)
    device_id = await prepare(client, session_id)
    assert (await client.post(f"/api/v1/sessions/{session_id}/start")).status_code == 200
    me = (await client.get("/api/v1/me")).json()["person"]["id"]
    headers = {"Authorization": "Bearer " + app.state.config.service_secret}
    utterance_id = str(uuid4())
    common = {"session_id": session_id, "utterance_id": utterance_id, "start_ms": 1000, "end_ms": 3000,
              "model_id": "test", "sources": [{"stream_id": device_id, "source_start_sample": 0,
                                               "source_end_sample": 32000, "is_primary": True}],
              "primary_stream_id": device_id}
    alternatives = [{"stream_id": device_id, "text": "je crochète", "level_db": -30.0, "snr_db": 20.0,
                     "avg_logprob": -0.2, "no_speech_prob": 0.01, "filtered": None, "secret": "x"}]
    final = {**common, "event_type": "utterance.final", "idempotency_key": "table:final:1", "revision": 1,
             "text": "je crochet", "person_id": None, "metadata": {
                 "pipeline": "table", "attribution": "presence", "alternatives": alternatives,
                 "speakers": [{"person_id": me, "probability": 0.6, "source": "presence"}],
                 "timing": {"speech_end_lag_ms": 300}, "evil": {"nested": "blob"}}}
    assert (await client.post("/internal/worker-events", json=final, headers=headers)).status_code == 200
    row = (await client.get(f"/api/v1/sessions/{session_id}/utterances")).json()[0]
    assert row["person_id"] is None and row["metadata"]["alternatives"][0]["text"] == "je crochète"
    assert "evil" not in row["metadata"] and "secret" not in row["metadata"]["alternatives"][0]

    classification = {**common, "event_type": "utterance.classification", "idempotency_key": "table:class:2",
                      "revision": 2, "text": "je crochet", "person_id": me, "speaker_confidence": 0.9,
                      "interpretation": {"clean_text": "Je crochète.", "category": "IN_CHARACTER",
                                         "category_confidence": 0.9, "needs_review": False, "edits": ["accord"]},
                      "metadata": {"pipeline": "table", "attribution": "presence", "alternatives": alternatives,
                                   "curation": {"model": "haiku", "speaker_changed": True, "discard": True,
                                                "latency_ms": 900}}}
    assert (await client.post("/internal/worker-events", json=classification, headers=headers)).status_code == 200
    snapshot = (await client.get(f"/api/v1/sessions/{session_id}/snapshot")).json()["utterances"][0]
    assert snapshot["person_id"] == me and snapshot["text"] == "Je crochète." and snapshot["raw_text"] == "je crochet"
    assert snapshot["metadata"]["curation"]["discard"] is True and snapshot["metadata"]["curation"]["speaker_changed"]
    assert snapshot["metadata"]["alternatives"][0]["stream_id"] == device_id
    revisions = (await client.get(f"/api/v1/sessions/{session_id}/utterances/{utterance_id}/revisions")).json()
    assert [rev["source_type"] for rev in revisions] == ["utterance.final", "utterance.classification"]
    assert revisions[1]["metadata"]["metadata"]["curation"]["model"] == "haiku"
    live = [e for e in await events_of(client, session_id, "utterance.classification")][-1]["payload"]
    assert live["utterance"]["metadata"]["curation"]["discard"] is True
