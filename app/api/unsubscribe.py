"""Unsubscribe link in admin emails. GET shows a confirm button (mail scanners open links, so a GET alone
must not unsubscribe anyone); POST unsubscribes, also used by Gmail's one-click List-Unsubscribe."""
import html
import uuid

from fastapi import APIRouter, Depends, Query
from fastapi.responses import HTMLResponse
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.models.user import User
from app.services import email

router = APIRouter(tags=["email"])


def _page(title: str, text: str, form: str = "") -> HTMLResponse:
    return HTMLResponse(f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">
<title>{html.escape(title)} · Friends</title>
<style>body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#F7F8FD;
font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#1B1B3A;padding:24px;box-sizing:border-box}}
main{{background:#fff;border-radius:24px;padding:32px 28px;max-width:420px;text-align:center}}
h1{{font-size:22px;margin:0 0 8px}}p{{color:#5F6488;line-height:1.5;margin:0 0 20px}}
button{{background:#D9480F;color:#fff;border:0;border-radius:22px;padding:14px 28px;font-size:16px;font-weight:600;cursor:pointer}}
a{{color:#D9480F}}</style></head><body><main><h1>{html.escape(title)}</h1><p>{text}</p>{form}</main></body></html>""")


def _valid(u: str, t: str) -> uuid.UUID | None:
    try:
        uid = uuid.UUID(u)
    except ValueError:
        return None
    return uid if email.check_unsub(str(uid), t) else None


@router.get("/email/unsubscribe", response_class=HTMLResponse, include_in_schema=False)
async def unsubscribe_page(u: str = Query(""), t: str = Query("")) -> HTMLResponse:
    if not _valid(u, t):
        return _page("Link not valid", "This unsubscribe link is broken or incomplete.")
    action = f"/email/unsubscribe?u={html.escape(u)}&amp;t={html.escape(t)}"
    return _page("Unsubscribe from Friends emails?", "You'll stop getting news and invites from Friends by email. "
                 "Your account stays as it is.",
                 f'<form method="post" action="{action}"><button type="submit">Unsubscribe</button></form>')


@router.post("/email/unsubscribe", response_class=HTMLResponse, include_in_schema=False)
async def unsubscribe(u: str = Query(""), t: str = Query(""), db: AsyncSession = Depends(get_db)) -> HTMLResponse:
    uid = _valid(u, t)
    if not uid:
        return _page("Link not valid", "This unsubscribe link is broken or incomplete.")
    await db.execute(update(User).where(User.id == uid).values(email_opt_out=True))
    await db.commit()
    return _page("You're unsubscribed", f'You won\'t get Friends emails any more. '
                 f'<a href="{html.escape(email.app_url())}">Open Friends</a>')
