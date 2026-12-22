"""Step 10: admin emails to every user. Unsubscribed, banned and Apple "Hide My Email" users are skipped,
every email carries a working unsubscribe link, and the admin API refuses to send while SMTP is off."""
import asyncio
import uuid
from datetime import timedelta

from sqlalchemy import select, update

from app.core.db import SessionLocal
from app.models.base import utcnow
from app.models.user import User
from app.services import email
from tests.helpers import client, signup
from tests.test_step6_admin import ANALYST, ROOT, admin_headers
from tests.test_step8_nudity import reset_connections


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
