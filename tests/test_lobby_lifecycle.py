"""A lobby is a campaign: stopped by the admin, restarted by the admin, and by nothing and nobody else."""
import re
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from conftest import Browser, lobby, prepare
from dungeonbot import models as m
from dungeonbot.retention import purge_expired
from dungeonbot.security import aware, now
from sqlalchemy import select, update

CONSENTS = ["capture", "voiceprint"]
ROOT = Path(__file__).resolve().parents[1]


def phone(app):
    return Browser(transport=httpx.ASGITransport(app=app), base_url="http://test")


class Campaign:
    """A table-link lobby with a seated player and a GM, a microphone and one line of transcript."""

    def __init__(self, app, client):
        self.app, self.client, self.phones, self.ids = app, client, {}, {}

    async def __aenter__(self):
        _, self.session = await lobby(self.client)
        self.base = f"/api/v1/sessions/{self.session}"
        await self.client.put(self.base + "/seats", json={"seats": [{"player": "Alice", "character": "Arin"},
                                                                     {"player": "Carole", "role": "gm"}]})
        link = (await self.client.post(self.base + "/seat-link")).json()["url"]
        self.link, self.token = link, link.split("#", 1)[1]
        seats = (await self.client.get(self.base + "/seats")).json()["seats"]
        for name in ("Alice", "Carole"):
            seat = next(row for row in seats if row["player"] == name)
            self.phones[name] = phone(self.app)
            reply = await self.phones[name].post("/api/v1/seat-invite/claim", json={
                "token": self.token, "seat_id": seat["id"], "consents": CONSENTS})
            assert reply.status_code == 200, reply.text
            self.ids[name] = reply.json()["person"]["id"]
        self.device = await prepare(self.client, self.session)
        assert (await self.client.post(self.base + "/start")).status_code == 200
        return self

    async def __aexit__(self, *_):
        for browser in self.phones.values():
            await browser.aclose()

    async def state(self):
        return (await self.client.get(self.base)).json()

    async def say(self, who, body, status=200):
        browser = self.client if who == "owner" else self.phones[who]
        reply = await browser.post(self.base + "/chat", json={"client_id": str(uuid4()), "body": body})
        assert reply.status_code == status, reply.text
        return reply.json()["messages"][0]

    async def hear(self, text, start, status=200, utterance=None, key=None):
        utterance = utterance or str(uuid4())
        event = {"schema_version": 1, "session_id": self.session, "event_type": "utterance.final",
                 "utterance_id": utterance, "revision": 1, "idempotency_key": key or f"worker:{utterance}:1:final",
                 "start_ms": start, "end_ms": start + 1000, "text": text, "model_id": "test-ASR",
                 "sources": [{"stream_id": self.device, "local_speaker_id": "0", "source_start_sample": start * 16,
                              "source_end_sample": (start + 1000) * 16}]}
        reply = await self.client.post("/internal/worker-events", json=event, headers={
            "Authorization": "Bearer " + self.app.state.config.service_secret})
        assert reply.status_code == status, reply.text
        return utterance

    async def stop(self):
        stopped = await self.client.post(self.base + "/stop")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["status"] == "ENDED"

    async def restart(self):
        restarted = await self.client.post(self.base + "/restart")
        assert restarted.status_code == 200, restarted.text
        assert restarted.json()["status"] == "READY"
        started = await self.client.post(self.base + "/start")
        assert started.status_code == 200, started.text
        assert started.json()["status"] == "LIVE"
        return started.json()

    async def rows(self, model, **where):
        async with self.app.state.db.sessions() as db:
            query = select(model)
            for key, value in where.items():
                query = query.where(getattr(model, key) == value)
            return list((await db.scalars(query)).all())


async def test_stop_then_restart_keeps_the_whole_campaign(app, client):
    async with Campaign(app, client) as table:
        before = await table.state()
        await table.hear("Avant l'arrêt.", 1000)
        await table.say("Carole", "/npc Gobelin +2 x2")
        said = await table.say("Alice", "Bonjour")
        async with app.state.db.sessions() as db:
            db.add(m.VoiceProfile(person_id=table.ids["Alice"], consent_id=(await db.scalar(select(m.Consent.id).where(
                m.Consent.person_id == table.ids["Alice"]))), expires_at=now() + timedelta(hours=1),
                embedding_ciphertext=b"x", model_id="test"))
            await db.commit()
        seq = before["last_seq"] if "last_seq" in before else 0
        await table.stop()
        stopped = await table.state()
        assert stopped["ended_at"] and stopped["started_at"] == before["started_at"]
        restarted = await table.restart()
        assert restarted["id"] == table.session and restarted["started_at"] == before["started_at"]
        assert restarted["ended_at"] is None
        assert restarted["last_seq"] > seq
        # Seats, NPCs, chat, transcript, device and voice are all still there.
        roster = (await table.phones["Alice"].get(table.base + "/roster")).json()["members"]
        assert {row["player"] for row in roster} >= {"Alice", "Carole"}
        carole = (await table.phones["Carole"].get(table.base + "/roster")).json()["members"]
        assert [npc["name"] for npc in next(row for row in carole if row["player"] == "Carole")["npcs"]] == ["Gobelin 1", "Gobelin 2"]
        assert said["id"] in {row["id"] for row in (await table.phones["Carole"].get(table.base + "/chat")).json()["messages"]}
        assert [row.raw_text for row in await table.rows(m.Utterance)] == ["Avant l'arrêt."]
        assert [row.id for row in await table.rows(m.CaptureDevice)] == [table.device]
        assert len(await table.rows(m.VoiceProfile)) == 1
        assert (await client.post(table.base + "/seat-link")).json()["url"] == table.link
        assert next(row for row in roster if row["player"] == "Alice")["voice_ready"] is True


async def test_new_audio_lands_after_the_old_timeline(app, client):
    async with Campaign(app, client) as table:
        await table.hear("Avant l'arrêt.", 1000)
        await table.stop()
        # Two weeks later: the origin did not move, so the audio socket places this line past the old ones.
        async with app.state.db.sessions() as db:
            started = (await db.get(m.Session, table.session)).started_at
            await db.execute(update(m.Session).where(m.Session.id == table.session)
                             .values(started_at=aware(started) - timedelta(days=14)))
            await db.commit()
        before = (await table.state())["started_at"]
        restarted = await table.restart()
        assert restarted["started_at"] == before
        session_ms = int((now() - aware((await table.rows(m.Session))[0].started_at)).total_seconds() * 1000)
        await table.hear("Après la relance.", session_ms)
        rows = sorted(await table.rows(m.Utterance), key=lambda row: row.start_ms)
        assert [row.raw_text for row in rows] == ["Avant l'arrêt.", "Après la relance."]
        events = (await client.get(table.base + "/events?after_seq=0")).json()
        assert [row["session_seq"] for row in events] == sorted({row["session_seq"] for row in events})


async def test_every_stop_is_announced_and_every_restart_too(app, client):
    async with Campaign(app, client) as table:
        for _ in range(3):
            await table.stop()
            await table.restart()
        await table.stop()
        kinds = [row["event_type"] for row in (await client.get(table.base + "/events?after_seq=0")).json()]
        assert kinds.count("session.ended") == 4 and kinds.count("session.reopened") == 3
        assert kinds.count("session.started") == 4


async def test_a_lobby_ended_before_this_rule_restarts(app, client):
    async with Campaign(app, client) as table:
        await table.stop()
        async with app.state.db.sessions() as db:
            await db.execute(update(m.CaptureDevice).where(m.CaptureDevice.id == table.device)
                             .values(status="DISCONNECTED"))
            await db.commit()
        await table.restart()  # no microphone left READY: the prepared one is restored, as after a pause
        assert (await table.rows(m.CaptureDevice))[0].status == "READY"


async def test_a_stop_stuck_in_stopping_can_be_restarted(app, client):
    async with Campaign(app, client) as table:
        async with app.state.db.sessions() as db:
            await db.execute(update(m.Session).where(m.Session.id == table.session).values(status="STOPPING"))
            await db.commit()
        assert (await client.post(table.base + "/restart")).json()["status"] == "READY"


@pytest.mark.parametrize("status", ["DRAFT", "READY", "LIVE", "PAUSED"])
async def test_restart_only_applies_to_a_stopped_lobby(app, client, status):
    async with Campaign(app, client) as table:
        async with app.state.db.sessions() as db:
            await db.execute(update(m.Session).where(m.Session.id == table.session).values(status=status))
            await db.commit()
        assert (await client.post(table.base + "/restart")).status_code == 409


async def test_only_a_manager_restarts(app, client):
    async with Campaign(app, client) as table:
        await table.stop()
        assert (await table.phones["Alice"].post(table.base + "/restart")).status_code == 403
        assert (await table.state())["status"] == "ENDED"


async def test_late_events_of_the_previous_run_are_still_kept(app, client):
    async with Campaign(app, client) as table:
        await table.stop()
        assert (await client.post(table.base + "/restart")).status_code == 200
        await table.hear("Fin du run précédent, livrée en retard.", 2000)  # READY, spool still delivering
        assert len(await table.rows(m.Utterance)) == 1


async def test_a_lobby_never_started_still_refuses_worker_events(app, client):
    _, session = await lobby(client)
    event = {"schema_version": 1, "session_id": session, "event_type": "audio.gap", "idempotency_key": "never-started-1"}
    reply = await client.post("/internal/worker-events", json=event, headers={
        "Authorization": "Bearer " + app.state.config.service_secret})
    assert reply.status_code == 409


async def test_a_stopped_lobby_stays_usable_and_records_nothing(app, client):
    async with Campaign(app, client) as table:
        await table.stop()
        assert (await table.say("Alice", "On attend la suite."))["kind"] == "say"
        assert (await table.say("Alice", "/roll d20"))["kind"] == "roll"
        assert (await table.say("Carole", "/npc Rat"))["kind"] == "system"
        assert (await table.say("Alice", "/regle Comment fonctionne la concentration ?"))["kind"] == "rule_question"
        seat = next(row for row in (await client.get(table.base + "/roster")).json()["members"] if row["player"] == "Alice")
        edited = await table.phones["Alice"].patch(table.base + f"/roster/{seat['seat_id']}", json={"initiative_bonus": 3})
        assert edited.status_code == 200, edited.text
        table_seats = (await client.get(table.base + "/seats")).json()["seats"]
        replaced = await client.put(table.base + "/seats", json={"seats": [
            {"id": row["id"], "player": row["player"], "character": row["character"], "role": row["role"]}
            for row in table_seats] + [{"player": "Nouvelle"}]})
        assert replaced.status_code == 200, replaced.text
        assert (await table.state())["status"] == "ENDED"


async def test_the_table_link_works_while_stopped(app, client):
    async with Campaign(app, client) as table:
        await table.stop()
        async with phone(app) as new, phone(app) as back:
            peek = await new.post("/api/v1/seat-invite/peek", json={"token": table.token})
            assert peek.status_code == 200 and peek.json()["status"] == "ENDED"
            joined = await new.post("/api/v1/seat-invite/claim", json={"token": table.token, "player": "Bob",
                                                                       "consents": CONSENTS})
            assert joined.status_code == 200, joined.text
            seat = next(row for row in peek.json()["seats"] if row["player"] == "Alice")
            taken = await back.post("/api/v1/seat-invite/claim", json={"token": table.token, "seat_id": seat["id"]})
            assert taken.status_code == 200, taken.text
            assert taken.json()["person"]["id"] == table.ids["Alice"]
            assert (await back.get(table.base + "/chat")).status_code == 200


async def test_links_outlive_their_old_expiry_dates(app, client):
    async with Campaign(app, client) as table:
        admin = (await client.post(table.base + "/admin-link")).json()["url"]
        assert (await client.post(table.base + "/admin-link")).json()["url"] == admin  # stable, as a bookmark must be
        async with app.state.db.sessions() as db:
            await db.execute(update(m.Invitation).values(expires_at=now() - timedelta(days=30)))
            session = await db.get(m.Session, table.session)
            session.settings_json = {**session.settings_json, "admin_links": [
                {**link, "expires_at": (now() - timedelta(days=30)).isoformat()}
                for link in session.settings_json["admin_links"]]}
            await db.commit()
        assert (await client.post(table.base + "/seat-link")).json()["url"] == table.link
        async with phone(app) as first, phone(app) as second:
            assert (await first.post("/api/v1/seat-invite/peek", json={"token": table.token})).status_code == 200
            session_id, token = admin.split("#", 1)[1].split(".")
            for browser in (first, second):  # several devices
                redeemed = await browser.post("/api/v1/admin-link/redeem", json={"session_id": session_id, "token": token})
                assert redeemed.status_code == 200, redeemed.text


async def test_renewing_replaces_the_links(app, client):
    async with Campaign(app, client) as table:
        admin = (await client.post(table.base + "/admin-link")).json()["url"]
        renewed = (await client.post(table.base + "/admin-link?renew=true")).json()["url"]
        assert renewed != admin
        session_id, token = admin.split("#", 1)[1].split(".")
        async with phone(app) as browser:
            old = await browser.post("/api/v1/admin-link/redeem", json={"session_id": session_id, "token": token})
            assert old.status_code == 404
            fresh = (await client.post(table.base + "/seat-link?renew=true")).json()["url"]
            assert fresh != table.link
            assert (await browser.post("/api/v1/seat-invite/peek", json={"token": table.token})).status_code == 410


async def test_a_seated_guest_stays_signed_in_for_the_campaign(app, client):
    async with Campaign(app, client) as table:
        auth = (await table.rows(m.AuthSession, person_id=table.ids["Alice"]))[0]
        assert aware(auth.expires_at) > now() + timedelta(days=300)
        await purge_expired_at(app, 200)
        assert (await table.phones["Alice"].get(table.base + "/chat")).status_code == 200


async def purge_expired_at(app, days):
    """A retention pass as if the campaign had rested that long."""
    async with app.state.db.sessions() as db:
        await db.execute(update(m.Person).values(created_at=now() - timedelta(days=days)))
        await db.commit()
        await purge_expired(db)


async def test_retention_keeps_a_stopped_lobby_whole(app, client):
    async with Campaign(app, client) as table:
        await table.hear("Avant l'arrêt.", 1000)
        async with app.state.db.sessions() as db:
            consent = await db.scalar(select(m.Consent.id).where(m.Consent.person_id == table.ids["Alice"]))
            db.add(m.VoiceProfile(person_id=table.ids["Alice"], consent_id=consent, expires_at=now() + timedelta(hours=1),
                                  embedding_ciphertext=b"x", model_id="test"))
            session = await db.get(m.Session, table.session)
            session.settings_json = {**session.settings_json, "transcript_retention_days": 1}
            await db.commit()
        await table.stop()
        async with app.state.db.sessions() as db:
            await db.execute(update(m.Session).where(m.Session.id == table.session)
                             .values(ended_at=now() - timedelta(days=60)))
            await db.execute(update(m.VoiceProfile).values(expires_at=now() - timedelta(days=30)))
            await db.commit()
        await purge_expired_at(app, 60)
        assert (await table.rows(m.Session)) and len(await table.rows(m.Utterance)) == 1
        voices = await table.rows(m.VoiceProfile)
        assert len(voices) == 1 and aware(voices[0].expires_at) > now()
        await table.restart()


async def test_a_released_seat_falls_back_to_the_usual_purge(app, client):
    async with Campaign(app, client) as table:
        async with app.state.db.sessions() as db:
            consent = await db.scalar(select(m.Consent.id).where(m.Consent.person_id == table.ids["Alice"]))
            db.add(m.VoiceProfile(person_id=table.ids["Alice"], consent_id=consent, expires_at=now() + timedelta(hours=1),
                                  embedding_ciphertext=b"x", model_id="test"))
            session = await db.get(m.Session, table.session)
            seats = [{key: value for key, value in seat.items() if key != "person_id"} if seat["player"] == "Alice" else seat
                     for seat in session.settings_json["table_seats"]]
            session.settings_json = {**session.settings_json, "table_seats": seats}
            await db.commit()
        await purge_expired_at(app, 2)
        assert await table.rows(m.VoiceProfile) == []


async def test_a_lobby_outside_the_table_link_keeps_its_retention(app, client):
    _, session_id = await lobby(client)
    await prepare(client, session_id)
    await client.post(f"/api/v1/sessions/{session_id}/start")
    await client.post(f"/api/v1/sessions/{session_id}/stop")
    async with app.state.db.sessions() as db:
        session = await db.get(m.Session, session_id)
        session.settings_json = {**session.settings_json, "transcript_retention_days": 1}
        session.ended_at = now() - timedelta(days=5)
        await db.commit()
        await purge_expired(db)
    async with app.state.db.sessions() as db:
        assert await db.get(m.Session, session_id) is None


async def test_deleting_is_the_admin_s_alone_and_refused_while_capturing(app, client):
    async with Campaign(app, client) as table:
        assert (await client.request("DELETE", table.base)).status_code == 409  # LIVE
        await table.stop()
        assert (await table.phones["Alice"].request("DELETE", table.base)).status_code == 403
        assert (await client.request("DELETE", table.base)).status_code == 204
        assert await table.rows(m.Session) == []


async def test_a_host_can_be_paired_on_a_stopped_lobby_and_again_after_a_restart(app, client):
    async with Campaign(app, client) as table:
        await table.stop()
        assert (await client.post(table.base + "/local-host")).status_code == 201
        assert (await client.post(table.base + "/restart")).status_code == 200
        assert (await client.post(table.base + "/local-host")).status_code == 201


# ------------------------------------------------------------------------- only the admin stops a lobby


async def test_retention_and_leaving_never_change_the_status(app, client):
    async with Campaign(app, client) as table:
        for browser in table.phones.values():  # everybody leaves
            await browser.post("/api/v1/auth/logout")
        await purge_expired_at(app, 30)
        app.state.presence.sessions.clear()
        assert (await table.state())["status"] == "LIVE"


async def test_a_worker_or_host_gone_never_changes_the_status(app, client):
    async with Campaign(app, client) as table:
        app.state.gpu.available = False
        assert (await table.state())["status"] == "LIVE"
        await app.state.hosts.disconnect(table.session)
        assert (await table.state())["status"] == "LIVE"


def test_the_status_is_only_written_by_the_admin_s_transition():
    """Closing a tab, reloading, a lost network: no such path writes Session.status, and none may."""
    writes = re.compile(r"\bsession\.status(?:\s*,\s*\w+(?:\.\w+)?)*\s*=[^=]|update\(m\.Session\)[^\n]*\n?[^\n]*values\(status=")
    found = {path.name for path in (ROOT / "apps/api/dungeonbot").glob("*.py")
             if writes.search(path.read_text(encoding="utf-8"))}
    assert found <= {"routes.py", "restore_privacy.py"}, found  # an operator's restore ends what was live
