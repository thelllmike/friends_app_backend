"""Step 7: search keywords (topics) with trending, and the 'all features free' switch."""
import random
import string

import pytest

from tests.helpers import client, set_setting, signup
from tests.wsutil import connect, expect, expect_none, redis_client, send, wait_queue_empty


@pytest.fixture(autouse=True)
async def _clean_queue():
    await wait_queue_empty()
    yield


def word() -> str:
    return "kw" + "".join(random.choices(string.ascii_lowercase, k=8))


async def online(u: dict):
    ws = await connect(u["access_token"])
    await expect(ws, "connected")
    return ws


async def test_topics_are_cleaned_and_reported():
    with client() as c:
        u = signup(c, profile={})
    ws = await online(u)
    await send(ws, type="join_queue", filters={"topics": ["  #Streaming ", "streaming", "nudes", "x", "Lo-fi Beats", "a" * 30,
                                                          "gaming", "music"]})
    s = await expect(ws, "searching")
    assert s["topics"] == ["streaming", "lo-fi beats", "gaming"]  # deduped, blocked/short/long dropped, max 3
    await ws.close()


async def test_shared_topic_is_matched_first():
    """A and B wait (both want France, so they can't match each other). C from France shares B's keyword."""
    kw = word()
    with client() as c:
        a = signup(c, profile={"country": "US"})
        b = signup(c, profile={"country": "US"})
        fr = signup(c, profile={"country": "FR"})
    wa, wb, wc = await online(a), await online(b), await online(fr)
    await send(wa, type="join_queue", filters={"country": "FR"})
    await expect(wa, "searching")
    await send(wb, type="join_queue", filters={"country": "FR", "topics": [kw]})
    await expect(wb, "searching")
    await expect_none(wa, "matched", 0.5)
    await send(wc, type="join_queue", filters={"topics": [kw.upper()]})
    m = await expect(wc, "matched")
    assert m["partner"]["id"] == b["user"]["id"] and m["shared_topics"] == [kw]
    assert (await expect(wb, "matched"))["shared_topics"] == [kw]
    await expect_none(wa, "matched", 0.5)
    for w in (wa, wb, wc):
        await w.close()


async def test_no_shared_topic_still_matches():
    with client() as c:
        a, b = signup(c, profile={}), signup(c, profile={})
    wa, wb = await online(a), await online(b)
    await send(wa, type="join_queue", filters={"topics": [word()]})
    await expect(wa, "searching")
    await send(wb, type="join_queue", filters={"topics": [word()]})
    m = await expect(wb, "matched")
    assert m["partner"]["id"] == a["user"]["id"] and m["shared_topics"] == []
    for w in (wa, wb):
        await w.close()


async def test_trending_counts_people_not_searches():
    kw = word()
    with client() as c:
        u1, u2 = signup(c, profile={}), signup(c, profile={})
    r = redis_client()
    for u, times in ((u1, 3), (u2, 0)):
        ws = await online(u)
        await send(ws, type="join_queue", filters={"country": "AQ", "topics": [kw]})
        await expect(ws, "searching")
        await r.delete("trend:cache")
        with client() as c:
            trending = {t["topic"]: t["people"] for t in c.get("/meta/trending-topics").json()["trending"]}
        # one person searching (even repeatedly) isn't trending yet
        assert kw not in trending if u is u1 else trending[kw] == 2
        for _ in range(times):
            await send(ws, type="join_queue", filters={"country": "AQ", "topics": [kw]})
            await expect(ws, "searching")
        await ws.close()
    with client() as c:
        body = c.get("/meta/trending-topics").json()
    assert "streaming" in body["suggested"]
    await r.aclose()


async def test_all_features_free_switch():
    with client() as c:
        u = signup(c, profile={"gender": "male"})
        female = signup(c, profile={"gender": "female"})
        me = c.get("/me", headers=u["headers"]).json()
        assert me["is_premium"] is False and me["features_free"] is False
        set_setting("all_features_free", True)
        try:
            me = c.get("/me", headers=u["headers"]).json()
            assert me["is_premium"] is True and me["features_free"] is True
            # real purchase status is unchanged
            assert c.get("/premium/status", headers=u["headers"]).json()["is_premium"] is False
            wu, wf = await online(u), await online(female)
            await send(wu, type="join_queue", filters={"gender": "female"})
            s = await expect(wu, "searching")
            assert s["premium"] and not s["filters_ignored"] and s["filters"]["gender"] == "female"
            await send(wf, type="join_queue")
            assert (await expect(wu, "matched"))["partner"]["id"] == female["user"]["id"]
            for w in (wu, wf):
                await w.close()
        finally:
            set_setting("all_features_free", False)


async def test_country_falls_back_to_anyone():
    """Wanting France with only a US person online: after country_fallback_seconds we match them anyway."""
    set_setting("country_fallback_seconds", 2)
    try:
        with client() as c:
            a = signup(c, profile={"country": "US"})
            b = signup(c, profile={"country": "US"})
        wa, wb = await online(a), await online(b)
        await send(wa, type="join_queue", filters={"country": "FR"})
        s = await expect(wa, "searching")
        assert s["filters"]["country"] == "FR" and s["country_relaxed"] is False
        await send(wb, type="join_queue")
        await expect(wb, "searching")
        await expect_none(wa, "matched", 1)  # still country-only for the first seconds
        relaxed = await expect(wa, "searching", timeout=4)
        assert relaxed["country_relaxed"] is True and relaxed["filters"]["country"] == "Anywhere"
        assert (await expect(wa, "matched"))["partner"]["id"] == b["user"]["id"]
        for w in (wa, wb):
            await w.close()
    finally:
        set_setting("country_fallback_seconds", 8)
