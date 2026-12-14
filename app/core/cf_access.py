"""Cloudflare Access check for the admin dashboard and admin API.

admin.<domain> is proxied by Cloudflare, and Cloudflare Access only lets approved people through. Cloudflare then
adds a signed token (Cf-Access-Jwt-Assertion) to every request it forwards. Checking that token here means the
admin pages and /admin API can't be reached any other way: not via the main domain, and not by calling the
server's IP directly. Off when CF_ACCESS_AUD is empty (local development, tests).
"""
import asyncio
import logging

import jwt
from jwt import PyJWKClient

from app.core.config import settings

log = logging.getLogger("friends.cf_access")
_jwks: PyJWKClient | None = None


def enabled() -> bool:
    return bool(settings.cf_access_aud and settings.cf_access_team_domain)


def protected(path: str) -> bool:
    return path == "/dashboard" or path.startswith(("/dashboard/", "/admin/"))


def _client() -> PyJWKClient:
    global _jwks
    if _jwks is None:  # Cloudflare's signing keys, cached for an hour
        _jwks = PyJWKClient(f"https://{settings.cf_access_team_domain}/cdn-cgi/access/certs",
                            cache_keys=True, lifespan=3600)
    return _jwks


async def verify(token: str | None) -> dict | None:
    """The token's claims (email, ...) if Cloudflare Access signed it for our admin app, else None."""
    if not token:
        return None
    try:
        key = await asyncio.to_thread(_client().get_signing_key_from_jwt, token)
        return jwt.decode(token, key.key, algorithms=["RS256"], audience=settings.cf_access_aud,
                          issuer=f"https://{settings.cf_access_team_domain}")
    except Exception as e:  # bad/expired token, wrong app, or keys unreachable: deny
        log.warning("cloudflare access token rejected: %s", e)
        return None
