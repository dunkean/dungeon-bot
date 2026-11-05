"""Prepared table: the lobby owner lists players / characters / GM, one table link, phones pick a seat,
consent, enroll their voice, and add more players sitting by the same phone. Unknown people blocked."""
import httpx
from conftest import Browser, lobby, prepare
from dungeonbot import models as m
from dungeonbot.realtime import session_roster

PCM = b"\1\0" * 160000


def phone(app):
    return Browser(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def setup_table(client, session_id):
    seats = (await client.put(f"/api/v1/sessions/{session_id}/seats", json={"seats": [
        {"player": "Alice", "character": "Arin"},
        {"player": "Bob", "character": "Brakka"},
        {"player": "Carole", "role": "gm"},
    ]})).json()["seats"]
    link = (await client.post(f"/api/v1/sessions/{session_id}/seat-link")).json()["url"]
    return seats, link.split("#", 1)[1]


async def enroll(browser, session_id, as_person=None):
    query = f"?session_id={session_id}" + (f"&as_person={as_person}" if as_person else "")
    started = await browser.post(f"/api/v1/voice-profiles/enroll/start{query}", json={})
    assert started.status_code == 201, started.text
    attempt = started.json()["attempt_id"]
    for _ in range(3):
        response = await browser.post(f"/api/v1/voice-profiles/enroll/{attempt}/takes{query}", content=PCM)
        assert response.status_code == 200, response.text
    done = await browser.post(f"/api/v1/voice-profiles/enroll/complete{query}", json={"attempt_id": attempt})
    assert done.status_code == 201, done.text


async def test_prepared_table_seat_claim_shared_phone_and_roster(app, client):
    _, session_id = await lobby(client)
    seats, token = await setup_table(client, session_id)
    assert [seat["claimed"] for seat in seats] == [False, False, False]
    # The table link is stable (the owner's screen can show the QR again).
    assert (await client.post(f"/api/v1/sessions/{session_id}/seat-link")).json()["url"].endswith(token)

    first = phone(app)
    try:
        peek = (await first.post("/api/v1/seat-invite/peek", json={"token": token})).json()
        assert {seat["player"] for seat in peek["seats"]} == {"Alice", "Bob", "Carole"}
        assert set(peek["consents"]) == {"capture", "voiceprint"} and peek["phone"] == []
        alice_seat = next(seat for seat in peek["seats"] if seat["player"] == "Alice")
        # Consents are mandatory.
        refused = await first.post("/api/v1/seat-invite/claim", json={"token": token, "seat_id": alice_seat["id"]})
        assert refused.status_code == 422
        alice = await first.post("/api/v1/seat-invite/claim", json={
            "token": token, "seat_id": alice_seat["id"], "consents": ["capture", "voiceprint"]})
        assert alice.status_code == 200, alice.text
        alice = alice.json()
        assert alice["companion"] is False and alice["resume"] and alice["person"]["display_name"] == "Alice"
        await enroll(first, session_id)

        # Same phone: "add a player" -> Bob becomes a companion of Alice's phone.
        bob_seat = next(seat for seat in peek["seats"] if seat["player"] == "Bob")
        bob = (await first.post("/api/v1/seat-invite/claim", json={
            "token": token, "seat_id": bob_seat["id"], "consents": ["capture", "voiceprint"]})).json()
        assert bob["companion"] is True
        assert (await first.get("/api/v1/me")).json()["person"]["id"] == alice["person"]["id"]  # still Alice's phone
        await enroll(first, session_id, as_person=bob["person"]["id"])

        state = (await first.get(f"/api/v1/sessions/{session_id}/phone")).json()
        assert {p["player"] for p in state["players"]} == {"Alice", "Bob"}
        assert all(p["voice_enrolled"] for p in state["players"])
        assert state["seats_total"] == 3 and state["seats_ready"] == 2

        # A stale resume code changes nothing: the link is enough (see tests/test_lobby_seats.py).
        other = phone(app)
        try:
            resumed = await other.post("/api/v1/seat-invite/claim", json={
                "token": token, "seat_id": alice_seat["id"], "resume": alice["resume"]})
            assert resumed.status_code == 200 and resumed.json()["person"]["id"] == alice["person"]["id"]
            # One more connection: the first phone stays Alice, and both devices see her companion.
            assert (await first.get("/api/v1/me")).json()["person"]["id"] == alice["person"]["id"]
            assert {p["player"] for p in (await other.get(f"/api/v1/sessions/{session_id}/phone")).json()["players"]} == {
                "Alice", "Bob"}
        finally:
            await other.aclose()

        # The generic invitation is refused on a prepared table (unknown people blocked).
        invitation = (await client.post(f"/api/v1/sessions/{session_id}/invite", json={})).json()
        stranger = phone(app)
        try:
            blocked = await stranger.post("/api/v1/invitations/redeem", json={
                "token": invitation["token"], "display_name": "Inconnu"})
            assert blocked.status_code == 409
        finally:
            await stranger.aclose()

        # Roster for the curation: seats (names, characters, GM), not the owner's screen.
        async with app.state.db.sessions() as db:
            roster = await session_roster(db, session_id)
            participant = await db.get(m.SessionParticipant, bob["seat"]["participant_id"])
            character = await db.get(m.Character, participant.character_id)
        assert {(row["name"], row["character"], row["role"]) for row in roster} == {
            ("Alice", "Arin", "player"), ("Bob", "Brakka", "player")}
        assert character.name == "Brakka"

        # Owner view: progress per seat; release frees a seat.
        owner = (await client.get(f"/api/v1/sessions/{session_id}/seats")).json()["seats"]
        assert [(seat["player"], seat["claimed"], seat["voice_enrolled"]) for seat in owner] == [
            ("Alice", True, True), ("Bob", True, True), ("Carole", False, False)]
        released = await client.post(f"/api/v1/sessions/{session_id}/seats/{bob_seat['id']}/release")
        assert released.status_code == 200
        assert next(s for s in released.json()["seats"] if s["player"] == "Bob")["claimed"] is False
        # Players cannot edit the table.
        assert (await first.put(f"/api/v1/sessions/{session_id}/seats", json={"seats": []})).status_code == 403
    finally:
        await first.aclose()


async def test_prepared_table_calibration_uses_seats_only(app, client):
    _, session_id = await lobby(client)
    _, token = await setup_table(client, session_id)
    first = phone(app)
    try:
        peek = (await first.post("/api/v1/seat-invite/peek", json={"token": token})).json()
        for name in ("Alice", "Carole"):
            seat = next(seat for seat in peek["seats"] if seat["player"] == name)
            claimed = await first.post("/api/v1/seat-invite/claim", json={
                "token": token, "seat_id": seat["id"], "consents": ["capture", "voiceprint"]})
            assert claimed.status_code == 200, claimed.text
        await prepare(client, session_id)
        assert (await client.post(f"/api/v1/sessions/{session_id}/start")).status_code == 200
        state = (await client.post(f"/api/v1/sessions/{session_id}/table/calibration", json={"op": "start"})).json()
        # Seated players first (voice + character), the GM seat last; the owner's screen is not a step.
        assert [(s["name"], s["style"]) for s in state["steps"]] == [
            ("Alice", "player"), ("Alice", "character"), ("Carole", "player"), ("Carole", "npc")]
    finally:
        await first.aclose()


async def test_rules_question_answer_shows_the_seated_asker(app, client):
    _, session_id = await lobby(client)
    _, token = await setup_table(client, session_id)
    first = phone(app)
    try:
        peek = (await first.post("/api/v1/seat-invite/peek", json={"token": token})).json()
        ids = {}
        for name in ("Alice", "Bob"):
            seat = next(seat for seat in peek["seats"] if seat["player"] == name)
            ids[name] = (await first.post("/api/v1/seat-invite/claim", json={
                "token": token, "seat_id": seat["id"], "consents": ["capture", "voiceprint"]})).json()["person"]["id"]
        from dungeonbot.knowledge import with_askers
        async with app.state.db.sessions() as db:
            session = await db.get(m.Session, session_id)
            job = m.KnowledgeJob(session_id=session_id, person_id=ids["Bob"], dedupe_key="k1", base_id="srd",
                                 base_revision="1", agent="rules", question="Attaque d'opportunité ?",
                                 source_hash="h", visibility="table")
            db.add(job)
            await db.flush()
            items = await with_askers(db, session, [job])
        assert items[0]["asker"] == "Bob (Brakka)"
        # A companion's private answers are read through the holder's phone.
        own = await first.get(f"/api/v1/sessions/{session_id}/knowledge/private-questions?as_person={ids['Bob']}")
        assert own.status_code == 200
        intruder = phone(app)
        try:
            other = await intruder.get(f"/api/v1/sessions/{session_id}/knowledge/private-questions?as_person={ids['Bob']}")
            assert other.status_code in {401, 403, 404}
        finally:
            await intruder.aclose()
    finally:
        await first.aclose()


async def test_open_table_typed_names_and_admin_link(app, client):
    _, session_id = await lobby(client)
    token = (await client.post(f"/api/v1/sessions/{session_id}/seat-link")).json()["url"].split("#", 1)[1]
    first = phone(app)
    try:
        peek = (await first.post("/api/v1/seat-invite/peek", json={"token": token})).json()
        assert peek["open"] is True and peek["seats"] == []
        assert (await first.post("/api/v1/seat-invite/claim", json={
            "token": token, "player": "  ", "consents": ["capture", "voiceprint"]})).status_code == 422
        lea = await first.post("/api/v1/seat-invite/claim", json={
            "token": token, "player": "Léa", "character": "Elwen", "consents": ["capture", "voiceprint"]})
        assert lea.status_code == 200, lea.text
        assert lea.json()["companion"] is False and lea.json()["seat"]["character"] == "Elwen"
        await enroll(first, session_id)
        # Same phone, second player typed in: companion of Léa's phone.
        tom = (await first.post("/api/v1/seat-invite/claim", json={
            "token": token, "player": "Tom", "character": "Brakka", "consents": ["capture", "voiceprint"]})).json()
        assert tom["companion"] is True
        await enroll(first, session_id, as_person=tom["person"]["id"])
        # A known name is that seat, never a duplicate; seats visible to the owner.
        dup = await first.post("/api/v1/seat-invite/claim", json={
            "token": token, "player": "léa", "consents": ["capture", "voiceprint"]})
        assert dup.status_code == 200 and dup.json()["person"]["id"] == lea.json()["person"]["id"]
        owner = (await client.get(f"/api/v1/sessions/{session_id}/seats")).json()["seats"]
        assert [(s["player"], s["character"], s["voice_enrolled"]) for s in owner] == [
            ("Léa", "Elwen", True), ("Tom", "Brakka", True)]
        async with app.state.db.sessions() as db:
            roster = await session_roster(db, session_id)
        assert {(r["name"], r["character"]) for r in roster} == {("Léa", "Elwen"), ("Tom", "Brakka")}
    finally:
        await first.aclose()

    # Owner's personal link: signs another device in as the owner, no password.
    url = (await client.post(f"/api/v1/sessions/{session_id}/admin-link")).json()["url"]
    sid, secret_token = url.split("#", 1)[1].split(".")
    device = phone(app)
    try:
        assert (await device.post("/api/v1/admin-link/redeem", json={
            "session_id": sid, "token": "x" * 20})).status_code == 404
        redeemed = await device.post("/api/v1/admin-link/redeem", json={"session_id": sid, "token": secret_token})
        assert redeemed.status_code == 200, redeemed.text
        session = (await device.get(f"/api/v1/sessions/{session_id}")).json()
        assert session["can_manage"] is True
        # A player cannot mint an owner link.
        player = phone(app)
        try:
            await player.post("/api/v1/seat-invite/claim", json={
                "token": token, "player": "Zoé", "consents": ["capture", "voiceprint"]})
            assert (await player.post(f"/api/v1/sessions/{session_id}/admin-link")).status_code == 403
        finally:
            await player.aclose()
    finally:
        await device.aclose()
