"""Admin emails to every user (e.g. "Friends is on the web: add it to your home screen").

Sent over SMTP, so any provider works (Brevo, Resend, Amazon SES, Hostinger…): see SMTP_* in config.
A campaign runs in the background at EMAIL_PER_SECOND; its progress lives in Redis (email:campaign) so the
admin panel can show it. Every email carries an unsubscribe link (and the one-click List-Unsubscribe header
Gmail and Yahoo require for bulk mail); unsubscribed, banned and deleted users are skipped.
"""
import asyncio
import hashlib
import hmac
import html
import logging
import smtplib
import ssl
import time
import uuid
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import SessionLocal
from app.core.redis import redis
from app.models.base import utcnow
from app.models.user import User

log = logging.getLogger("friends.email")

APPLE_RELAY = "%@privaterelay.appleid.com"
PROGRESS = "email:campaign"  # Redis hash: status, subject, total, sent, failed, started_at, finished_at
ALIVE = "email:sending"  # refreshed while a campaign runs; gone = the server restarted mid-send
_tasks: set[asyncio.Task] = set()  # keep running campaigns referenced


def configured() -> bool:
    return bool(settings.smtp_host and settings.email_from)


def app_url() -> str:
    return settings.public_base_url.rstrip("/") + "/app/"


# ---- unsubscribe -------------------------------------------------------------------------------

def unsub_token(user_id: uuid.UUID | str) -> str:
    return hmac.new(settings.jwt_secret.encode(), f"unsub:{user_id}".encode(), hashlib.sha256).hexdigest()[:32]


def unsub_url(user_id: uuid.UUID | str) -> str:
    return f"{settings.public_base_url.rstrip('/')}/email/unsubscribe?u={user_id}&t={unsub_token(user_id)}"


def check_unsub(user_id: str, token: str) -> bool:
    return hmac.compare_digest(unsub_token(user_id), token or "")


# ---- audience ----------------------------------------------------------------------------------

def _audience():
    now = utcnow()
    q = select(User.id, User.email).where(
        User.email.is_not(None), User.email != "",
        User.email_opt_out.is_(False),
        User.permanently_banned.is_(False),
        or_(User.banned_until.is_(None), User.banned_until < now),
    )
    if not settings.email_include_apple_relay:
        q = q.where(User.email.not_ilike(APPLE_RELAY))
    return q


async def audience_size(db: AsyncSession) -> dict:
    users = (await db.execute(select(func.count()).select_from(_audience().subquery()))).scalar_one()
    relay = 0
    if not settings.email_include_apple_relay:
        relay = (await db.execute(select(func.count()).select_from(User).where(
            User.email.ilike(APPLE_RELAY), User.email_opt_out.is_(False)))).scalar_one()
    return {"users": int(users), "apple_relay_skipped": int(relay)}


# ---- message -----------------------------------------------------------------------------------

def build(to: str, subject: str, body: str, button_text: str, button_url: str, unsubscribe: str | None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = settings.email_from
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=(parseaddr(settings.email_from)[1].split("@")[-1] or None))
    if settings.email_reply_to:
        msg["Reply-To"] = settings.email_reply_to
    if unsubscribe:
        msg["List-Unsubscribe"] = f"<{unsubscribe}>"
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"

    footer = "You're getting this because you have a Friends account."
    text = f"{body}\n\n{button_text}: {button_url}\n\n--\n{footer}"
    if unsubscribe:
        text += f"\nUnsubscribe: {unsubscribe}"
    msg.set_content(text)

    paras = "".join(
        f'<p style="margin:0 0 16px;font-size:16px;line-height:24px;color:#1B1B3A">{html.escape(p).replace(chr(10), "<br>")}</p>'
        for p in body.strip().split("\n\n") if p.strip())
    unsub_html = (f' <a href="{html.escape(unsubscribe)}" style="color:#5F6488">Unsubscribe</a>' if unsubscribe else "")
    msg.add_alternative(f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"></head>
<body style="margin:0;background:#F7F8FD">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#F7F8FD;padding:24px 12px">
<tr><td align="center"><table role="presentation" width="100%" cellpadding="0" cellspacing="0"
 style="max-width:520px;background:#fff;border-radius:24px;padding:32px 28px;font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif">
<tr><td>
<div style="font-size:24px;font-weight:700;color:#D9480F;margin-bottom:20px">Friends</div>
{paras}
<a href="{html.escape(button_url)}" style="display:inline-block;margin-top:8px;background:#D9480F;color:#fff;text-decoration:none;
 font-weight:600;font-size:16px;padding:14px 28px;border-radius:22px">{html.escape(button_text)}</a>
</td></tr></table>
<p style="max-width:520px;font-family:Helvetica,Arial,sans-serif;font-size:12px;line-height:18px;color:#5F6488;margin:16px auto 0">
{html.escape(footer)}{unsub_html}</p>
</td></tr></table></body></html>""", subtype="html")
    return msg


# ---- SMTP --------------------------------------------------------------------------------------

def _connect() -> smtplib.SMTP:
    ctx = ssl.create_default_context()
    if settings.smtp_security == "ssl":
        conn: smtplib.SMTP = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=30, context=ctx)
    else:
        conn = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30)
        if settings.smtp_security == "starttls":
            conn.starttls(context=ctx)
    if settings.smtp_user:
        conn.login(settings.smtp_user, settings.smtp_password)
    return conn


class Mailer:
    """One SMTP connection reused for many messages (sync; call from a thread)."""

    def __init__(self) -> None:
        self.conn: smtplib.SMTP | None = None

    def send(self, msg: EmailMessage) -> None:
        for attempt in (1, 2):
            try:
                if self.conn is None:
                    self.conn = _connect()
                self.conn.send_message(msg)
                return
            except (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, ConnectionError, TimeoutError):
                self.close()
                if attempt == 2:
                    raise

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.quit()
            except Exception:  # noqa: BLE001 - already broken
                pass
            self.conn = None


async def send_one(to: str, subject: str, body: str, button_text: str, button_url: str) -> None:
    """A single email (the admin's test send). Raises on failure."""
    mailer = Mailer()
    try:
        await asyncio.to_thread(mailer.send, build(to, subject, body, button_text, button_url, None))
    finally:
        await asyncio.to_thread(mailer.close)


# ---- campaign ----------------------------------------------------------------------------------

async def progress() -> dict | None:
    p = await redis.hgetall(PROGRESS)
    if not p:
        return None
    p = {(k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v) for k, v in p.items()}
    for k in ("total", "sent", "failed"):
        p[k] = int(p.get(k) or 0)
    if p.get("status") == "running" and not await redis.exists(ALIVE):
        p["status"] = "interrupted"
    return p


async def running() -> bool:
    return bool(await redis.exists(ALIVE))


async def start_campaign(subject: str, body: str, button_text: str, button_url: str) -> int:
    """Start sending in the background. Returns how many users it will go to."""
    async with SessionLocal() as db:
        rows = [(uid, em) for uid, em in (await db.execute(_audience())).all()]
    await redis.delete(PROGRESS)
    await redis.hset(PROGRESS, mapping={"status": "running", "subject": subject, "total": len(rows), "sent": 0,
                                        "failed": 0, "started_at": utcnow().isoformat(), "finished_at": ""})
    await redis.set(ALIVE, "1", ex=120)
    task = asyncio.create_task(_run(rows, subject, body, button_text, button_url))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return len(rows)


async def _run(rows: list[tuple[uuid.UUID, str]], subject: str, body: str, button_text: str, button_url: str) -> None:
    mailer, sent, failed = Mailer(), 0, 0
    gap = 1 / max(settings.email_per_second, 0.1)
    status = "done"
    try:
        for i, (uid, to) in enumerate(rows):
            t0 = time.monotonic()
            try:
                await asyncio.to_thread(mailer.send, build(to, subject, body, button_text, button_url, unsub_url(uid)))
                sent += 1
            except smtplib.SMTPRecipientsRefused:
                failed += 1  # bad address: skip it
            except smtplib.SMTPAuthenticationError:
                log.exception("email: SMTP login failed, stopping")
                status = "failed"
                break
            except Exception:  # noqa: BLE001 - one bad send must not stop the rest
                log.exception("email to user %s failed", uid)
                failed += 1
            if i % 10 == 9 or i == len(rows) - 1:
                await redis.hset(PROGRESS, mapping={"sent": sent, "failed": failed})
                await redis.set(ALIVE, "1", ex=120)
            await asyncio.sleep(max(0.0, gap - (time.monotonic() - t0)))
    except asyncio.CancelledError:
        status = "stopped"
        raise
    finally:
        await asyncio.to_thread(mailer.close)
        await redis.delete(ALIVE)
        await redis.hset(PROGRESS, mapping={"status": status, "sent": sent, "failed": failed,
                                            "finished_at": utcnow().isoformat()})
        log.info("email campaign %s: sent %s, failed %s of %s", status, sent, failed, len(rows))
