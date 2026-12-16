"""Reports, blocks and bans."""
import base64
import binascii
import logging
import uuid
from datetime import timedelta

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.models.base import utcnow
from app.models.call import CallRoom
from app.models.safety import Ban, Block, Report, ReportEvidence
from app.models.user import User
from app.services import app_settings, blocks, nudity

log = logging.getLogger("friends.moderation")


async def partner_in_room(db: AsyncSession, room_id: uuid.UUID, me: uuid.UUID) -> uuid.UUID:
    room = await db.get(CallRoom, room_id)
    if not room or me not in (room.caller_id, room.callee_id):
        raise AppError(404, "room_not_found", "Call not found")
    other = room.callee_id if room.caller_id == me else room.caller_id
    if other is None:
        raise AppError(404, "user_not_found", "That user no longer exists")
    return other


async def block(db: AsyncSession, me: User, target: uuid.UUID, room_id: uuid.UUID | None = None) -> None:
    if target == me.id:
        raise AppError(400, "invalid_target", "You can't block yourself")
    if not await db.get(User, target):
        raise AppError(404, "user_not_found", "User not found")
    exists = (await db.execute(select(Block).where(Block.blocker_id == me.id, Block.blocked_id == target))
              ).scalar_one_or_none()
    if not exists:
        db.add(Block(blocker_id=me.id, blocked_id=target, room_id=room_id))
        await db.commit()
    await blocks.invalidate(me.id, target)


async def unblock(db: AsyncSession, me: User, target: uuid.UUID) -> None:
    row = (await db.execute(select(Block).where(Block.blocker_id == me.id, Block.blocked_id == target))
           ).scalar_one_or_none()
    if not row:
        raise AppError(404, "not_found", "User is not blocked")
    await db.delete(row)
    await db.commit()
    await blocks.invalidate(me.id, target)


async def create_report(db: AsyncSession, me: User, room_id: uuid.UUID, reason: str, details: str | None) -> Report:
    reported = await partner_in_room(db, room_id, me.id)
    dup = (await db.execute(select(Report).where(Report.reporter_id == me.id, Report.room_id == room_id))
           ).scalar_one_or_none()
    if dup:
        return dup  # idempotent: one report per call per reporter
    report = Report(reporter_id=me.id, reported_id=reported, room_id=room_id, reason=reason, details=details)
    db.add(report)
    await db.commit()
    await maybe_auto_ban(db, reported)
    return report


async def maybe_auto_ban(db: AsyncSession, user_id: uuid.UUID) -> bool:
    """Temp-ban once `report_threshold` distinct users reported them within `report_window_hours`."""
    cfg = await app_settings.get_all(db)
    since = utcnow() - timedelta(hours=int(cfg["report_window_hours"]))
    distinct = (await db.execute(
        select(func.count(func.distinct(Report.reporter_id))).where(
            Report.reported_id == user_id, Report.created_at >= since, Report.status != "dismissed")
    )).scalar_one()
    user = await db.get(User, user_id)
    if not user or user.is_banned() or distinct < int(cfg["report_threshold"]):
        return False
    await ban(db, user, hours=int(cfg["auto_ban_hours"]), reason=f"auto: {distinct} reports", source="auto")
    return True


NUDITY_BAN_REASON = "nudity check"
EVIDENCE_LATE_MINUTES = 10  # a picture is accepted while the call is on or up to this long after it ended
FALSE_FLAGS_PER_WEEK = 3  # reporters whose pictures were clean this often no longer trigger automatic bans


async def check_nudity_evidence(db: AsyncSession, reporter: User, report: Report, snapshot: str) -> str | None:
    """Check the picture sent with a nudity report; ban the reported user if the model is confident.

    Returns the verdict, or None when the picture was not used."""
    cfg = await app_settings.get_all(db)
    if not cfg["nudity_check_enabled"] or not report.reported_id or not report.room_id:
        return None
    if await db.get(ReportEvidence, report.id):
        return None  # repeated report of the same call
    room = await db.get(CallRoom, report.room_id)
    if room:
        await db.refresh(room)  # the call may have just been ended (and its times saved) by another session
    # Only calls that really showed video, reported during the call or just after it.
    if not room or room.connected_at is None or (
            room.ended_at and room.ended_at < utcnow() - timedelta(minutes=EVIDENCE_LATE_MINUTES)):
        return None
    try:
        raw = base64.b64decode(snapshot.split(",", 1)[1] if snapshot.startswith("data:") else snapshot, validate=True)
        jpeg = nudity.prepare(raw)
    except (binascii.Error, ValueError, nudity.BadImage):
        log.info("report %s: unusable picture", report.id)
        return None

    verdict, score, labels = await nudity.check(jpeg, int(cfg["nudity_ban_confidence"]) / 100)
    db.add(ReportEvidence(report_id=report.id, image=jpeg, verdict=verdict, score=score, labels=labels))
    await db.commit()
    log.info("report %s nudity check verdict=%s score=%.2f", report.id, verdict, score)
    if verdict != "nudity":
        return verdict

    # Someone whose reports keep turning out clean could be sending fake pictures: leave theirs to admins.
    false_flags = (await db.execute(select(func.count()).select_from(ReportEvidence).join(
        Report, Report.id == ReportEvidence.report_id).where(
        Report.reporter_id == reporter.id, ReportEvidence.verdict == "clean",
        ReportEvidence.created_at >= utcnow() - timedelta(days=7)))).scalar_one()
    user = await db.get(User, report.reported_id)
    if false_flags >= FALSE_FLAGS_PER_WEEK or not user or user.is_banned():
        return verdict
    before = (await db.execute(select(func.count()).select_from(Ban).where(
        Ban.user_id == user.id, Ban.reason.like(f"{NUDITY_BAN_REASON}%")))).scalar_one()
    days = int(cfg["nudity_ban_days"]) * (1 if before == 0 else 3 if before == 1 else 10)
    report.status, report.reviewed_at = "actioned", utcnow()
    report.review_note = f"Automatic: nudity check {round(score * 100)}%, banned {days} days"
    await ban(db, user, hours=days * 24, reason=f"{NUDITY_BAN_REASON} {round(score * 100)}% (report {report.id})",
              source="auto")
    return verdict


async def delete_old_evidence(db: AsyncSession) -> int:
    cfg = await app_settings.get_all(db)
    cutoff = utcnow() - timedelta(days=int(cfg["evidence_keep_days"]))
    res = await db.execute(delete(ReportEvidence).where(ReportEvidence.created_at < cutoff))
    await db.commit()
    return res.rowcount or 0


async def ban(db: AsyncSession, user: User, hours: int | None, reason: str, source: str,
              admin_id: uuid.UUID | None = None) -> Ban:
    """hours=None -> permanent."""
    expires = None if hours is None else utcnow() + timedelta(hours=hours)
    if expires is None:
        user.permanently_banned = True
    else:
        user.banned_until = max(filter(None, [user.banned_until, expires]))
    row = Ban(user_id=user.id, reason=reason[:255], source=source, admin_id=admin_id, expires_at=expires)
    db.add(row)
    await db.commit()
    log.warning("user banned id=%s source=%s hours=%s reason=%s", user.id, source, hours, reason)
    from app.ws.manager import manager

    await manager.force_disconnect(user.id, "banned")  # their session cleanup ends any active call
    return row


async def unban(db: AsyncSession, user: User, admin_id: uuid.UUID | None) -> None:
    user.permanently_banned = False
    user.banned_until = None
    await db.execute(update(Ban).where(Ban.user_id == user.id, Ban.lifted_at.is_(None),
                                       or_(Ban.expires_at.is_(None), Ban.expires_at > utcnow()))
                     .values(lifted_at=utcnow(), lifted_by=admin_id))
    await db.commit()
    log.info("user unbanned id=%s by=%s", user.id, admin_id)
