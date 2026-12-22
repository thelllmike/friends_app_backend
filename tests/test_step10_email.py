"""Step 10: admin emails to every user. Unsubscribed, banned and Apple "Hide My Email" users are skipped,
every email carries a working unsubscribe link, and the admin API refuses to send while SMTP is off."""
import asyncio
import smtplib
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from app.core.db import SessionLocal
from app.models.base import utcnow
from app.models.user import User
from app.services import email
from tests.helpers import client, signup
from tests.test_step6_admin import ANALYST, ROOT, admin_headers
from tests.test_step8_nudity import reset_connections


@pytest.fixture(autouse=True)
async def _drop_connections():
    """Close in-process DB/Redis connections even when a test fails, so the next test's event loop is clean."""
    yield
    await reset_connections()


def new_user(c) -> uuid.UUID:
    return uuid.UUID(signup(c, profile={})["user"]["id"])


async def set_user(uid: uuid.UUID, **values) -> None:
    async with SessionLocal() as db:
        await db.execute(update(User).where(User.id == uid).values(**values))
        await db.commit()


async def opted_out(uid: uuid.UUID) -> bool:
    async with SessionLocal() as db:
        return (await db.execute(select(User.email_opt_out).where(User.id == uid))).scalar_one()


async def test_campaign_skips_unsubscribed_banned_and_apple_relay(monkeypatch):
    tag = uuid.uuid4().hex[:8]
    with client() as c:
        ok, out, banned, relay = (new_user(c) for _ in range(4))
    addr = {ok: f"ok-{tag}@example.com", out: f"out-{tag}@example.com", banned: f"ban-{tag}@example.com",
            relay: f"{tag}@privaterelay.appleid.com"}
    for uid, a in addr.items():
        await set_user(uid, email=a)
    await set_user(out, email_opt_out=True)
    await set_user(banned, banned_until=utcnow() + timedelta(days=1))

    got = []
    monkeypatch.setattr(email.Mailer, "send", lambda self, msg: got.append(msg))
    monkeypatch.setattr(email.Mailer, "close", lambda self: None)
    monkeypatch.setattr(email.settings, "email_per_second", 1000)
    monkeypatch.setattr(email.settings, "email_from", "Friends <hello@friendstv.tech>")

    total = await email.start_campaign("Friends is on the web", "Hi!\n\nAdd it to your home screen.", "Open Friends",
                                       email.app_url())
    await asyncio.gather(*email._tasks)
    to = {m["To"] for m in got}
    assert addr[ok] in to
    assert not to & {addr[out], addr[banned], addr[relay]}
    assert total == len(got)

    m = next(m for m in got if m["To"] == addr[ok])
    assert m["Subject"] == "Friends is on the web" and m["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert email.unsub_url(ok) in m["List-Unsubscribe"]
    html_part = m.get_body(("html",)).get_content()
    assert "Add it to your home screen." in html_part and email.app_url() in html_part and "Unsubscribe" in html_part

    p = await email.progress()
    assert p["status"] == "done" and p["sent"] == total and p["failed"] == 0
    await reset_connections()


async def test_unsubscribe_link():
    with client() as c:
        uid = new_user(c)
        good = email.unsub_url(uid).split("/email/unsubscribe")[1]
        # Opening the link (or a mail scanner fetching it) only shows the button.
        r = c.get(f"/email/unsubscribe{good}")
        assert r.status_code == 200 and "<form" in r.text
        assert not await opted_out(uid)
        await reset_connections()
        # A wrong token does nothing.
        r = c.post(f"/email/unsubscribe?u={uid}&t={'0' * 32}")
        assert "not valid" in r.text
        assert not await opted_out(uid)
        await reset_connections()
        r = c.post(f"/email/unsubscribe{good}")
        assert r.status_code == 200 and "unsubscribed" in r.text
        assert await opted_out(uid)
    await reset_connections()


def test_admin_email_api():
    with client() as c:
        h = admin_headers(c, ROOT)
        st = c.get("/admin/email", headers=h).json()
        assert {"configured", "users", "apple_relay_skipped", "next_send_in", "campaign", "app_url"} <= set(st)
        body = {"subject": "Hello", "body": "We're on the web"}
        # Analysts can look but not send.
        assert c.post("/admin/email/broadcast", json=body, headers=admin_headers(c, ANALYST)).status_code == 403
        assert c.post("/admin/email/broadcast", json={"subject": "", "body": "x"}, headers=h).status_code == 422
        assert c.post("/admin/email/broadcast", json={**body, "button_url": "javascript:alert(1)"},
                      headers=h).status_code == 422
        if not st["configured"]:  # the test server has no SMTP
            r = c.post("/admin/email/broadcast", json=body, headers=h)
            assert r.status_code == 409 and r.json()["error"]["code"] == "email_off"
            assert c.post("/admin/email/test", json=body, headers=h).status_code == 409


async def test_paused_campaign_continues_with_only_the_rest(monkeypatch):
    """The provider refuses for a while -> pause; Continue sends only to users who didn't get it yet."""
    tag, n_users = uuid.uuid4().hex[:8], email.PAUSE_AFTER + 2  # enough to pause even on an empty database
    with client() as c:
        ids = [new_user(c) for _ in range(n_users)]
    for n, uid in enumerate(ids):
        await set_user(uid, email=f"r{n}-{tag}@example.com")
    monkeypatch.setattr(email.settings, "email_per_second", 1000)
    monkeypatch.setattr(email.Mailer, "close", lambda self: None)

    sent: list[str] = []
    refusing = {"on": False}

    def fake_send(self, msg):
        if refusing["on"]:
            raise smtplib.SMTPDataError(550, b"5.4.6 Unusual sending activity detected")
        sent.append(msg["To"])
        if len(sent) == 1:
            refusing["on"] = True  # after the first email the provider starts refusing

    monkeypatch.setattr(email.Mailer, "send", fake_send)
    await email.start_campaign("Hi", "Body", "Open", email.app_url())
    await asyncio.gather(*email._tasks)
    p = await email.progress()
    assert p["status"] == "paused" and p["resumable"] and "5.4.6" in p["last_error"]
    assert p["sent"] == 1 and p["failed"] == email.PAUSE_AFTER
    first = sent[0]

    refusing["on"] = False
    left = await email.resume()
    await asyncio.gather(*email._tasks)
    p = await email.progress()
    assert left == p["total"] - 1 and p["status"] == "done"
    assert sent.count(first) == 1  # nobody gets it twice
    assert {f"r{n}-{tag}@example.com" for n in range(n_users)} <= set(sent)
    await reset_connections()


async def test_interrupted_campaign_resumes_after_restart_but_old_style_ones_do_not(monkeypatch):
    from app.core.redis import redis

    monkeypatch.setattr(email.settings, "email_per_second", 1000)
    monkeypatch.setattr(email.Mailer, "close", lambda self: None)
    sent: list[str] = []
    monkeypatch.setattr(email.Mailer, "send", lambda self, msg: sent.append(msg["To"]))

    # A send from before recipients were recorded (no message text saved): never continued automatically.
    await redis.delete(email.PROGRESS, email.DONE, email.ALIVE)
    await redis.hset(email.PROGRESS, mapping={"status": "running", "subject": "Old", "total": 9, "sent": 3, "failed": 0})
    p = await email.progress()
    assert p["status"] == "interrupted" and not p["resumable"]
    await email.resume_after_restart()
    assert not email._tasks and not sent

    # A current one cut off by a restart carries on by itself.
    await email.start_campaign("New", "Body", "Open", email.app_url())
    for t in list(email._tasks):
        t.cancel()
    await asyncio.gather(*email._tasks, return_exceptions=True)
    already = len(sent)
    await redis.hset(email.PROGRESS, "status", "running")  # as if the process died mid-send
    await redis.delete(email.ALIVE)
    await email.resume_after_restart()
    await asyncio.gather(*email._tasks)
    p = await email.progress()
    assert p["status"] == "done" and p["sent"] == p["total"] and len(sent) >= already
    assert len(sent) == len(set(sent))  # nobody twice
    await reset_connections()
