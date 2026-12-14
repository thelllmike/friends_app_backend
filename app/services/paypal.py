"""PayPal Orders API v2 for web payments.

The browser shows PayPal's buttons; the server creates the order (so the price always comes from our
plans table) and captures it after the buyer approves. A captured payment buys one plan period.
"""
import logging
import time

import httpx

from app.core.config import settings
from app.core.errors import AppError

log = logging.getLogger("friends.paypal")

_BASE = {"sandbox": "https://api-m.sandbox.paypal.com", "live": "https://api-m.paypal.com"}
_token: tuple[str, float] | None = None  # (access token, expires at)


def enabled() -> bool:
    return bool(settings.paypal_client_id and settings.paypal_client_secret)


def _base() -> str:
    return _BASE["live" if settings.paypal_env == "live" else "sandbox"]


async def _access_token(c: httpx.AsyncClient) -> str:
    global _token
    if _token and _token[1] > time.time() + 60:
        return _token[0]
    r = await c.post(f"{_base()}/v1/oauth2/token", data={"grant_type": "client_credentials"},
                     auth=(settings.paypal_client_id, settings.paypal_client_secret))
    if r.status_code != 200:
        log.error("paypal token failed status=%s body=%s", r.status_code, r.text[:300])
        raise AppError(502, "payment_unavailable", "PayPal is not available right now")
    d = r.json()
    _token = (d["access_token"], time.time() + int(d.get("expires_in", 300)))
    return _token[0]


async def _call(method: str, path: str, json: dict | None = None) -> httpx.Response:
    if not enabled():
        raise AppError(503, "payment_unavailable", "PayPal payments are not set up")
    async with httpx.AsyncClient(timeout=20) as c:
        tok = await _access_token(c)
        return await c.request(method, f"{_base()}{path}", json=json,
                               headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})


def money(cents: int) -> str:
    return f"{cents / 100:.2f}"


async def create_order(*, custom_id: str, description: str, cents: int, currency: str, reference: str) -> str:
    body = {
        "intent": "CAPTURE",
        "purchase_units": [{
            "reference_id": reference,
            "custom_id": custom_id,
            "description": description,
            "amount": {"currency_code": currency, "value": money(cents)},
        }],
        "payment_source": {"paypal": {"experience_context": {
            "brand_name": "Friends", "shipping_preference": "NO_SHIPPING", "user_action": "PAY_NOW"}}},
    }
    r = await _call("POST", "/v2/checkout/orders", body)
    if r.status_code not in (200, 201):
        log.error("paypal create order failed status=%s body=%s", r.status_code, r.text[:500])
        raise AppError(502, "payment_failed", "Could not start the PayPal payment")
    return r.json()["id"]


async def capture_order(order_id: str) -> dict:
    """Capture an approved order. Returns the order; capturing twice returns the already-captured order."""
    r = await _call("POST", f"/v2/checkout/orders/{order_id}/capture")
    if r.status_code in (200, 201):
        return r.json()
    issue = ""
    try:
        issue = (r.json().get("details") or [{}])[0].get("issue", "")
    except ValueError:
        pass
    if issue == "ORDER_ALREADY_CAPTURED":
        g = await _call("GET", f"/v2/checkout/orders/{order_id}")
        if g.status_code == 200:
            return g.json()
    if issue == "INSTRUMENT_DECLINED":
        raise AppError(402, "payment_declined", "PayPal declined that payment method. Try another one.")
    log.error("paypal capture failed order=%s status=%s body=%s", order_id, r.status_code, r.text[:500])
    raise AppError(400, "payment_failed", "The PayPal payment could not be completed")
