from conftest import lobby, prepare
from dungeonbot import models as m


async def test_registered_and_suspended_devices_cannot_request_audio_tickets(client):
    _, session = await lobby(client)
    state = (await client.get(f"/api/v1/sessions/{session}")).json()
    await client.post("/api/v1/consents", json={"scope": "capture", "granted": True})
    device = (
        await client.post(
            f"/api/v1/sessions/{session}/devices",
            json={"name": "Micro", "participant_ids": [state["own_participant_id"]]},
        )
    ).json()["id"]
    ticket = f"/api/v1/sessions/{session}/tickets"
    body = {"purpose": "audio", "device_id": device}
    assert (await client.post(ticket, json=body)).status_code == 409
    path = f"/api/v1/sessions/{session}/devices/{device}"
    await client.patch(path, json={"status": "READY"})
    assert (await client.post(ticket, json=body)).status_code == 200
    await client.patch(path, json={"status": "SUSPENDED"})
    assert (await client.post(ticket, json=body)).status_code == 409


async def test_reconnect_reserves_capacity_and_muted_status_cannot_bypass_quota(client, app):
    app.state.config.max_devices_per_session = 1
    _, session = await lobby(client)
    first = await prepare(client, session)
    state = (await client.get(f"/api/v1/sessions/{session}")).json()
    second = (
        await client.post(
            f"/api/v1/sessions/{session}/devices",
            json={"name": "Deuxième", "participant_ids": [state["own_participant_id"]]},
        )
    ).json()["id"]
    second_path = f"/api/v1/sessions/{session}/devices/{second}"
    assert (await client.patch(second_path, json={"status": "MUTED"})).status_code == 409
    async with app.state.db.sessions() as db:
        (await db.get(m.CaptureDevice, second)).status = "DISCONNECTED"
        await db.commit()
    body = {"purpose": "audio", "device_id": second}
    ticket = f"/api/v1/sessions/{session}/tickets"
    assert (await client.post(ticket, json=body)).status_code == 409
    await client.patch(f"/api/v1/sessions/{session}/devices/{first}", json={"status": "REGISTERED"})
    assert (await client.post(ticket, json=body)).status_code == 200
    async with app.state.db.sessions() as db:
        assert (await db.get(m.CaptureDevice, second)).status == "READY"


async def test_resume_restores_disconnected_microphone_only_with_current_consent(client, app):
    _, session = await lobby(client)
    device = await prepare(client, session)
    assert (await client.post(f"/api/v1/sessions/{session}/start")).status_code == 200
    assert (await client.post(f"/api/v1/sessions/{session}/pause")).status_code == 200
    async with app.state.db.sessions() as db:
        (await db.get(m.CaptureDevice, device)).status = "DISCONNECTED"
        await db.commit()
    assert (await client.post(f"/api/v1/sessions/{session}/resume")).status_code == 200
    async with app.state.db.sessions() as db:
        assert (await db.get(m.CaptureDevice, device)).status == "READY"
    await client.post(f"/api/v1/sessions/{session}/pause")
    await client.post("/api/v1/consents", json={"scope": "capture", "granted": False})
    async with app.state.db.sessions() as db:
        (await db.get(m.CaptureDevice, device)).status = "DISCONNECTED"
        await db.commit()
    assert (await client.post(f"/api/v1/sessions/{session}/resume")).status_code == 409
