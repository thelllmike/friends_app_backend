"""Step 8: nudity reports carry a picture that NudeNet checks; confident hits ban automatically."""
import base64
import io
import uuid

import pytest
from PIL import Image

from app.core.db import SessionLocal, engine
from app.core.redis import redis
from app.models.safety import Ban, Report, ReportEvidence
from app.models.user import User
from app.services import moderation, nudity
from tests.helpers import client, signup
from tests.test_step4_safety import pair
from tests.test_step6_admin import ROOT, admin_headers
from tests.wsutil import expect, send, wait_queue_empty


@pytest.fixture(autouse=True)
async def _clean_queue():
    await wait_queue_empty()
    yield


async def reset_connections():
    """In-process DB/Redis connections belong to the running test's event loop: drop them before it ends."""
    await engine.dispose()
    await redis.connection_pool.disconnect()


def picture(fmt: str = "JPEG") -> str:
    img = Image.new("RGB", (480, 360), (40, 120, 200))
    for x in range(100, 200):
        for y in range(100, 160):
            img.putpixel((x, y), (250, 250, 250))
    out = io.BytesIO()
    img.save(out, fmt)
    return f"data:image/{fmt.lower()};base64," + base64.b64encode(out.getvalue()).decode()


async def connected_pair(a: dict, b: dict):
    wa, wb, room = await pair(a["access_token"], b["access_token"])
    await send(wb, type="answer", room_id=room, sdp={"type": "answer", "sdp": "x"})  # = video connected
    await expect(wa, "answer")
    return wa, wb, room


async def evidence(report_id: str) -> ReportEvidence | None:
    async with SessionLocal() as db:
        ev = await db.get(ReportEvidence, uuid.UUID(report_id))
    await reset_connections()
    return ev


async def test_clean_picture_is_checked_stored_and_not_banned():
    with client() as c:
        a, b = signup(c, profile={}), signup(c, profile={})
        wa, wb, room = await connected_pair(a, b)
        r = c.post("/reports", json={"room_id": room, "reason": "nudity_or_sexual", "snapshot": picture()},
                   headers=a["headers"])
        assert r.status_code == 201, r.text
        ev = await evidence(r.json()["id"])
        assert ev and ev.verdict == "clean" and ev.score < 0.35  # real NudeNet run
        assert Image.open(io.BytesIO(ev.image)).format == "JPEG"
        assert c.get("/me", headers=b["headers"]).status_code == 200  # not banned

        root = admin_headers(c, ROOT)
        d = c.get(f"/admin/reports/{r.json()['id']}", headers=root).json()
        assert d["evidence"]["verdict"] == "clean"
        img = c.get(f"/admin/reports/{r.json()['id']}/evidence", headers=root)
        assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg"
        assert img.headers["cache-control"] == "no-store"
        assert c.get(f"/admin/reports/{r.json()['id']}/evidence").status_code == 401
        q = c.get("/admin/reports", headers=root).json()["items"]
        assert q and all("nudity_check" in x for x in q)
    await wa.close(); await wb.close()


async def test_picture_ignored_for_other_reasons_unconnected_calls_and_garbage():
    with client() as c:
        a, b = signup(c, profile={}), signup(c, profile={})
        wa, wb, room = await pair(a["access_token"], b["access_token"])  # never connected
        r = c.post("/reports", json={"room_id": room, "reason": "nudity_or_sexual", "snapshot": picture()},
                   headers=a["headers"])
        assert r.status_code == 201 and await evidence(r.json()["id"]) is None
        await expect(wb, "partner_left"); await wa.close(); await wb.close()

        a, b = signup(c, profile={}), signup(c, profile={})
        wa, wb, room = await connected_pair(a, b)
        r = c.post("/reports", json={"room_id": room, "reason": "spam_or_scam", "snapshot": picture()},
                   headers=a["headers"])
        assert await evidence(r.json()["id"]) is None
        await expect(wb, "partner_left"); await wa.close(); await wb.close()

        a, b = signup(c, profile={}), signup(c, profile={})
        wa, wb, room = await connected_pair(a, b)
        r = c.post("/reports", json={"room_id": room, "reason": "nudity_or_sexual",
                                     "snapshot": base64.b64encode(b"not an image at all").decode()},
                   headers=a["headers"])
        assert r.status_code == 201 and await evidence(r.json()["id"]) is None
        assert c.post("/reports", json={"room_id": room, "reason": "nudity_or_sexual", "snapshot": "x" * 900_001},
                      headers=a["headers"]).status_code == 422
    await wa.close(); await wb.close()


async def test_confident_nudity_bans_and_repeat_offences_last_longer(monkeypatch):
    monkeypatch.setattr(nudity, "_detect", lambda jpeg: (0.91, [{"class": "FEMALE_BREAST_EXPOSED", "score": 0.91}]))
    with client() as c:
        offender = signup(c, profile={"display_name": "Offender"})
        hours = []
        for _ in range(2):
            a = signup(c, profile={})
            wa, wb, room = await connected_pair(a, offender)
            r = c.post("/reports", json={"room_id": room, "reason": "nudity_or_sexual"}, headers=a["headers"])
            await wa.close(); await wb.close()
            async with SessionLocal() as db:
                rep = await db.get(Report, uuid.UUID(r.json()["id"]))
                me = await db.get(User, uuid.UUID(a["user"]["id"]))
                assert await moderation.check_nudity_evidence(db, me, rep, picture("PNG")) == "nudity"
                await db.refresh(rep)
                assert rep.status == "actioned" and "nudity check 91%" in rep.review_note
                u = await db.get(User, uuid.UUID(offender["user"]["id"]))
                assert u.is_banned()
                ban = (await db.execute(Ban.__table__.select().where(Ban.user_id == u.id)
                                        .order_by(Ban.created_at.desc()))).first()
                hours.append(round((ban.expires_at - ban.created_at).total_seconds() / 3600))
                await moderation.unban(db, u, None)
            await reset_connections()
        assert hours == [72, 216]  # 3 days, then 9 days


async def test_reporter_with_clean_pictures_cannot_trigger_bans(monkeypatch):
    with client() as c:
        liar = signup(c, profile={})
        for _ in range(3):  # three clean pictures this week
            b = signup(c, profile={})
            wa, wb, room = await connected_pair(liar, b)
            c.post("/reports", json={"room_id": room, "reason": "nudity_or_sexual", "snapshot": picture()},
                   headers=liar["headers"])
            await wa.close(); await wb.close()
        monkeypatch.setattr(nudity, "_detect", lambda jpeg: (0.95, [{"class": "MALE_GENITALIA_EXPOSED", "score": 0.95}]))
        victim = signup(c, profile={})
        wa, wb, room = await connected_pair(liar, victim)
        r = c.post("/reports", json={"room_id": room, "reason": "nudity_or_sexual"}, headers=liar["headers"])
        await wa.close(); await wb.close()
        async with SessionLocal() as db:
            rep = await db.get(Report, uuid.UUID(r.json()["id"]))
            me = await db.get(User, uuid.UUID(liar["user"]["id"]))
            assert await moderation.check_nudity_evidence(db, me, rep, picture()) == "nudity"
            assert not (await db.get(User, uuid.UUID(victim["user"]["id"]))).is_banned()
            assert (await db.get(Report, rep.id)).status == "open"  # left for an admin
        await reset_connections()
