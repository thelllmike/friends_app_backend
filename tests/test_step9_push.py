"""Step 9: phones register for push; "people are online" alerts go to opted-in phones that aren't in the
app, at most once per cooldown, and uninstalled phones are forgotten."""
import uuid

from app.core.db import SessionLocal
from app.models.push import PushToken
from app.services import presence, push
from tests.helpers import client, signup
from tests.test_step8_nudity import reset_connections


def token() -> str:
    return f"ExponentPushToken[{uuid.uuid4().hex[:22]}]"


async def run_alerts(monkeypatch, online: int = 50, fail: set[str] | None = None) -> list[str]:
    sent: list[str] = []

    async def fake_send(messages):
        out = []
        for m in messages:
            if fail and m["to"] in fail:
                out.append({"status": "error", "details": {"error": "DeviceNotRegistered"}})
            else:
                sent.append(m["to"])
                out.append({"status": "ok", "id": "x"})
        return out

    async def fake_count():
        return online

    monkeypatch.setattr(push, "send", fake_send)
    monkeypatch.setattr(presence, "cached_online_count", fake_count)
    async with SessionLocal() as db:
        await push.send_online_alerts(db)
    await reset_connections()
    return sent


async def stored(tok: str) -> PushToken | None:
    async with SessionLocal() as db:
        row = await db.get(PushToken, tok)
    await reset_connections()
    return row


async def test_register_switch_and_remove():
    tok = token()
    with client() as c:
        a = signup(c, profile={})
        r = c.put("/me/push", json={"token": "not-a-token-at-all", "platform": "android"}, headers=a["headers"])
        assert r.status_code == 422
        r = c.put("/me/push", json={"token": tok, "platform": "android"}, headers=a["headers"])
        assert r.status_code == 200 and r.json() == {"online_alerts": True}
        r = c.put("/me/push", json={"token": tok, "platform": "android", "online_alerts": False}, headers=a["headers"])
        assert r.json() == {"online_alerts": False}
        # another account signs in on the same phone: the token moves to it
        b = signup(c, profile={})
        c.put("/me/push", json={"token": tok, "platform": "android"}, headers=b["headers"])
        row = await stored(tok)
        assert str(row.user_id) == b["user"]["id"] and row.online_alerts
        assert c.post("/me/push/remove", json={"token": tok}, headers=b["headers"]).status_code == 204
    assert await stored(tok) is None


async def test_alerts_only_opted_in_offline_once_per_cooldown(monkeypatch):
    on, off, busy, gone = token(), token(), token(), token()
    with client() as c:
        users = {}
        for tok, alerts in ((on, True), (off, False), (busy, True), (gone, True)):
            u = signup(c, profile={})
            users[tok] = u
            c.put("/me/push", json={"token": tok, "platform": "ios", "online_alerts": alerts}, headers=u["headers"])
    await presence.mark_online(uuid.UUID(users[busy]["user"]["id"]), "ios", "US")  # using the app right now
    await reset_connections()

    assert set(await run_alerts(monkeypatch, online=1)) & {on, off, busy, gone} == set()  # below 20 people
    sent = await run_alerts(monkeypatch, fail={gone})
    assert on in sent and off not in sent and busy not in sent
    assert await stored(gone) is None  # uninstalled: forgotten
    assert (await stored(on)).last_alert_at is not None
    assert on not in await run_alerts(monkeypatch)  # once per 24 hours

    await presence.mark_offline(uuid.UUID(users[busy]["user"]["id"]))
    await reset_connections()


async def test_admin_broadcast_reaches_opted_in_phones_and_is_rate_limited(monkeypatch):
    from app.core.redis import redis
    from tests.test_step6_admin import ROOT, admin_headers

    on, off = token(), token()
    with client() as c:
        for tok, alerts in ((on, True), (off, False)):
            u = signup(c, profile={})
            c.put("/me/push", json={"token": tok, "platform": "android", "online_alerts": alerts}, headers=u["headers"])
    await redis.delete("push:broadcast")
    await reset_connections()

    got: list[dict] = []

    async def fake_send(messages):
        got.extend(messages)
        return [{"status": "ok"} for _ in messages]

    monkeypatch.setattr(push, "send", fake_send)
    async with SessionLocal() as db:
        n = await push.audience_size(db)
        sent, _ = await push.broadcast(db, "We're live", "Lots of people are on now")
    await reset_connections()
    to = {m["to"] for m in got}
    assert on in to and off not in to and sent == len(got) and n >= 1
    assert all(m["title"] == "We're live" for m in got)

    with client() as c:
        h = admin_headers(c, ROOT)
        assert c.get("/admin/push", headers=h).json()["phones"] >= 1
        assert c.post("/admin/push/broadcast", json={"title": "", "body": "x"}, headers=h).status_code == 422
        await redis.set("push:broadcast", "1", ex=600)  # one was just sent
        await reset_connections()
        r = c.post("/admin/push/broadcast", json={"title": "Hi", "body": "Again"}, headers=h)
        assert r.status_code == 429 and "min" in r.json()["error"]["message"]
    await redis.delete("push:broadcast")
    await reset_connections()
