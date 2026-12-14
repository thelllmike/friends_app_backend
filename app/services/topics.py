"""Search keywords ("topics"): what a user wants to talk about right now, e.g. "streaming".

Topics are free text typed (or picked from trending) before a search. Matching prefers someone who shares a
topic; it never waits for one. Trending counts how many different people searched each topic in the last
24 hours, in hourly Redis buckets:

trend:{YYYYMMDDHH}        ZSET topic -> distinct searchers that hour (expires after 26h)
trend:seen:{uid}:{topic}  STRING (TTL 1h) so one person searching again doesn't count twice
trend:cache               STRING (TTL) cached /meta/trending-topics answer
"""
import json
import re
import time
import unicodedata

from app.core.redis import redis
from app.services import app_settings

MAX_TOPICS = 3
MIN_LEN, MAX_LEN = 2, 24
TREND_HOURS = 24
TREND_MIN_PEOPLE = 2  # a topic shows as trending only once 2+ different people searched it
_CACHE_KEY, _CACHE_TTL = "trend:cache", 60

# Never matched on or shown as trending (admins can add more in settings: hidden_topics).
_BLOCKED = {
    "sex", "sexy", "nude", "nudes", "naked", "porn", "xxx", "nsfw", "horny", "dick", "cock", "pussy", "boobs",
    "tits", "cum", "fuck", "onlyfans", "rape", "nigger", "nigga", "faggot", "fag", "slut", "whore", "jerk off",
    "18+", "kik", "snap", "snapchat", "telegram", "whatsapp", "instagram", "insta",
}
_ALLOWED = re.compile(r"^[\w+#&.' -]+$")


def normalize(raw: object) -> str | None:
    """One keyword -> lowercase, single-spaced, or None if it's not usable."""
    if not isinstance(raw, str):
        return None
    t = unicodedata.normalize("NFKC", raw).strip().lower().lstrip("#")
    t = re.sub(r"\s+", " ", t)
    if not (MIN_LEN <= len(t) <= MAX_LEN) or not _ALLOWED.match(t) or t.isdigit():
        return None
    return t


def _blocked(t: str, hidden: set[str]) -> bool:
    words = set(re.split(r"[\s.&'-]+", t))
    return t in _BLOCKED or t in hidden or bool(words & _BLOCKED) or bool(words & hidden)


async def clean(raw: object) -> list[str]:
    """Up to MAX_TOPICS usable, allowed, de-duplicated keywords from the client's list."""
    if not isinstance(raw, list):
        return []
    hidden = {str(x).lower() for x in await app_settings.get("hidden_topics")}
    out: list[str] = []
    for item in raw[:10]:
        t = normalize(item)
        if t and t not in out and not _blocked(t, hidden):
            out.append(t)
        if len(out) == MAX_TOPICS:
            break
    return out


def _bucket(ts: float) -> str:
    return "trend:" + time.strftime("%Y%m%d%H", time.gmtime(ts))


async def record(uid: str, topics: list[str]) -> None:
    """Count this person once per topic per hour toward trending."""
    if not topics:
        return
    now = time.time()
    key = _bucket(now)
    for t in topics:
        if await redis.set(f"trend:seen:{uid}:{t}", 1, nx=True, ex=3600):
            async with redis.pipeline(transaction=False) as p:
                p.zincrby(key, 1, t)
                p.expire(key, 26 * 3600)
                await p.execute()


async def trending(limit: int = 12) -> dict:
    """{"trending": [{"topic", "people"}...], "suggested": [...]} for the home screen."""
    cached = await redis.get(_CACHE_KEY)
    if cached:
        return json.loads(cached)
    now = time.time()
    async with redis.pipeline(transaction=False) as p:
        for h in range(TREND_HOURS):
            p.zrange(_bucket(now - h * 3600), 0, -1, withscores=True)
        buckets = await p.execute()
    totals: dict[str, float] = {}
    for rows in buckets:
        for topic, score in rows:
            topic = topic.decode() if isinstance(topic, bytes) else topic
            totals[topic] = totals.get(topic, 0) + score
    flags = await app_settings.get_all()
    hidden = {str(x).lower() for x in flags["hidden_topics"]}
    top = sorted(((t, int(n)) for t, n in totals.items() if n >= TREND_MIN_PEOPLE and not _blocked(t, hidden)),
                 key=lambda x: (-x[1], x[0]))[:limit]
    suggested = [t for t in (normalize(x) for x in flags["suggested_topics"]) if t and not _blocked(t, hidden)]
    out = {"trending": [{"topic": t, "people": n} for t, n in top], "suggested": suggested}
    await redis.set(_CACHE_KEY, json.dumps(out), ex=_CACHE_TTL)
    return out
