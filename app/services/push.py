"""Push notifications: phones through Expo's push service (it delivers to Apple and Google for us), browsers
and the installed web app through web push (VAPID; keys in config).

The only push the app sends today: "lots of people are online", to phones that turned it on, at most
once per `online_alerts_hours_between` hours each, and never to someone who is using the app right now.
"""
import asyncio
import hashlib
import json
import logging
import time
from datetime import timedelta
from email.utils import parseaddr
from urllib.parse import urlsplit

import httpx
from pywebpush import WebPushException, webpush
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.redis import redis
from app.models.base import utcnow
from app.models.push import PushToken
from app.models.user import User
from app.services import app_settings, presence

log = logging.getLogger("friends.push")

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
BATCH = 100  # Expo accepts up to 100 messages per request
PER_RUN = 2000  # phones alerted per scheduler run at most; the rest get it on the next run


def valid_token(token: str) -> bool:
    return token.startswith(("ExponentPushToken[", "ExpoPushToken[")) and token.endswith("]") and len(token) <= 255


def web_token(endpoint: str) -> str:
    return "web:" + hashlib.sha256(endpoint.encode()).hexdigest()[:40]


# Only the browsers' own push services: the server POSTs to this address, so never an arbitrary host.
WEB_PUSH_HOSTS = ("fcm.googleapis.com", "updates.push.services.mozilla.com", ".push.apple.com",
                  ".notify.windows.com", "push.services.mozilla.com")


def valid_web_endpoint(endpoint: str) -> bool:
    host = urlsplit(endpoint).hostname or ""
    return endpoint.startswith("https://") and any(host == h.lstrip(".") or host.endswith(h) for h in WEB_PUSH_HOSTS)


def web_enabled() -> bool:
    return bool(settings.vapid_public_key and settings.vapid_private_key)


async def register(db: AsyncSession, user: User, token: str, platform: str, online_alerts: bool,
                   web_sub: dict | None = None) -> PushToken:
    row = await db.get(PushToken, token)
    if row is None:
        row = PushToken(token=token, user_id=user.id, platform=platform, online_alerts=online_alerts, web_sub=web_sub)
        db.add(row)
    else:  # same phone: maybe another account signed in, or the user changed the switch
        row.user_id, row.platform, row.online_alerts = user.id, platform, online_alerts
        if web_sub is not None:
            row.web_sub = web_sub
    await db.commit()
    return row


async def unregister(db: AsyncSession, user: User, token: str) -> None:
    await db.execute(delete(PushToken).where(PushToken.token == token, PushToken.user_id == user.id))
    await db.commit()


async def send(messages: list[dict]) -> list[dict]:
    """Send messages to Expo; returns one ticket per message ({"status": "ok"|"error", ...})."""
    tickets: list[dict] = []
    async with httpx.AsyncClient(timeout=20) as c:
        for i in range(0, len(messages), BATCH):
            chunk = messages[i:i + BATCH]
            try:
                r = await c.post(EXPO_PUSH_URL, json=chunk, headers={"Accept": "application/json"})
                r.raise_for_status()
                tickets += r.json().get("data", [])
            except Exception as e:  # network trouble: count this chunk as failed, try again next time
                log.warning("push send failed: %s", e)
                tickets += [{"status": "error", "message": str(e), "details": {"error": "SendFailed"}}] * len(chunk)
    return tickets


WEB_CONCURRENCY = 10


def vapid_subject() -> str:
    """Contact for push services: VAPID_SUBJECT, else the site (https) or the email sender address."""
    if settings.vapid_subject:
        return settings.vapid_subject
    if settings.public_base_url.startswith("https://"):
        return settings.public_base_url
    return "mailto:" + (parseaddr(settings.email_from)[1] or "admin@localhost")


def _web_one(sub: dict, payload: str) -> dict:
    try:
        webpush(sub, data=payload, vapid_private_key=settings.vapid_private_key,
                vapid_claims={"sub": vapid_subject()}, ttl=6 * 3600, timeout=15)
        return {"status": "ok"}
    except WebPushException as e:
        code = getattr(e.response, "status_code", None)
        if code in (404, 410):  # the browser unsubscribed or the subscription expired
            return {"status": "error", "details": {"error": "DeviceNotRegistered"}}
        return {"status": "error", "message": str(e)[:200]}
    except Exception as e:  # noqa: BLE001 - network trouble: try again next time
        return {"status": "error", "message": str(e)[:200]}


async def send_web(subs: list[dict], messages: list[dict]) -> list[dict]:
    """Web push to browsers; same ticket shape as send()."""
    if not web_enabled():
        return [{"status": "error", "message": "web push is off"}] * len(subs)
    sem = asyncio.Semaphore(WEB_CONCURRENCY)

    async def one(sub: dict, m: dict) -> dict:
        payload = json.dumps({"title": m["title"], "body": m["body"], "data": m.get("data") or {}})
        async with sem:
            return await asyncio.to_thread(_web_one, sub, payload)

    return list(await asyncio.gather(*(one(s, m) for s, m in zip(subs, messages))))


def online_message(token: str, count: int) -> dict:
    return {
        "to": token,
        "title": "People are online now",
        "body": f"{count} people are on Friends TV right now. Tap to meet someone new.",
        "sound": "default",
        "priority": "normal",
        "channelId": "online",
        "data": {"kind": "online"},  # tapping opens the app on Home
    }


async def send_online_alerts(db: AsyncSession) -> int:
    """Returns how many phones were sent an alert."""
    s = await app_settings.get_all(db)
    if not s.get("online_alerts_enabled") or s.get("maintenance_mode"):
        return 0
    count = await presence.cached_online_count()
    if count < int(s.get("online_alerts_min_people") or 1):
        return 0
    now = utcnow()
    cutoff = now - timedelta(hours=float(s.get("online_alerts_hours_between") or 24))
    live = set(await redis.zrangebyscore("online:all", time.time() - presence.PRESENCE_TTL, "+inf"))
    rows = (await db.execute(_audience().where(
        or_(PushToken.last_alert_at.is_(None), PushToken.last_alert_at < cutoff)).limit(PER_RUN * 2))).scalars().all()
    rows = [r for r in rows if str(r.user_id) not in live][:PER_RUN]
    if not rows:
        return 0
    sent, gone = await _deliver(db, rows, [online_message(r.token, count) for r in rows], now)
    log.info("online alerts: %s online, sent %s, removed %s", count, sent, gone)
    return sent


async def _deliver(db: AsyncSession, rows: list[PushToken], messages: list[dict], now) -> tuple[int, int]:
    """Send, stamp last_alert_at on delivered phones and forget uninstalled ones. Returns (sent, removed)."""
    web = [i for i, r in enumerate(rows) if r.web_sub]
    phones = [i for i, r in enumerate(rows) if not r.web_sub]
    tickets: list[dict] = [{}] * len(rows)
    if phones:
        for i, t in zip(phones, await send([messages[i] for i in phones])):
            tickets[i] = t
    if web:
        for i, t in zip(web, await send_web([rows[i].web_sub for i in web], [messages[i] for i in web])):
            tickets[i] = t
    gone, sent = [], []
    for r, t in zip(rows, tickets):
        if t.get("status") == "ok":
            sent.append(r.token)
        elif (t.get("details") or {}).get("error") == "DeviceNotRegistered":
            gone.append(r.token)  # app uninstalled or notifications turned off in the phone's settings
    if sent:
        await db.execute(update(PushToken).where(PushToken.token.in_(sent)).values(last_alert_at=now))
    if gone:
        await db.execute(delete(PushToken).where(PushToken.token.in_(gone)))
    await db.commit()
    return len(sent), len(gone)


def _audience():
    now = utcnow()
    q = select(PushToken).join(User, User.id == PushToken.user_id).where(
        PushToken.online_alerts.is_(True),
        User.permanently_banned.is_(False),
        or_(User.banned_until.is_(None), User.banned_until < now),
    )
    return q if web_enabled() else q.where(PushToken.web_sub.is_(None))


async def audience_size(db: AsyncSession) -> int:
    return int((await db.execute(select(func.count()).select_from(_audience().subquery()))).scalar_one())


async def broadcast(db: AsyncSession, title: str, body: str) -> tuple[int, int]:
    """An admin's own message to every phone that turned notifications on. Returns (sent, removed)."""
    rows = list((await db.execute(_audience())).scalars().all())
    if not rows:
        return 0, 0
    messages = [{"to": r.token, "title": title, "body": body, "sound": "default", "priority": "normal",
                 "channelId": "online", "data": {"kind": "admin"}} for r in rows]
    sent, gone = await _deliver(db, rows, messages, utcnow())
    log.info("admin broadcast: sent %s, removed %s", sent, gone)
    return sent, gone
