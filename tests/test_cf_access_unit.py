"""Cloudflare Access token check (unit test with a locally generated key; no network)."""
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.core import cf_access
from app.core.config import settings

TEAM, AUD = "friends-test.cloudflareaccess.com", "aud-tag-123"


@pytest.fixture
def keys(monkeypatch):
    good = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(settings, "cf_access_team_domain", TEAM)
    monkeypatch.setattr(settings, "cf_access_aud", AUD)

    class FakeJWKS:
        def get_signing_key_from_jwt(self, _token):
            return type("K", (), {"key": good.public_key()})()

    monkeypatch.setattr(cf_access, "_client", lambda: FakeJWKS())
    return good, other


def token(key, **over) -> str:
    claims = {"aud": [AUD], "iss": f"https://{TEAM}", "email": "boss@example.com", "exp": int(time.time()) + 600}
    claims.update(over)
    return jwt.encode(claims, key, algorithm="RS256")


async def test_valid_token_accepted(keys):
    good, _ = keys
    assert (await cf_access.verify(token(good)))["email"] == "boss@example.com"


@pytest.mark.parametrize("bad", ["missing", "other_key", "wrong_aud", "wrong_issuer", "expired"])
async def test_bad_tokens_rejected(keys, bad):
    good, other = keys
    t = {"missing": None, "other_key": token(other), "wrong_aud": token(good, aud=["someone-else"]),
         "wrong_issuer": token(good, iss="https://evil.cloudflareaccess.com"),
         "expired": token(good, exp=int(time.time()) - 60)}[bad]
    assert await cf_access.verify(t) is None


def test_protected_paths_and_off_by_default():
    assert cf_access.protected("/dashboard") and cf_access.protected("/dashboard/js/app.js")
    assert cf_access.protected("/admin/overview")
    assert not cf_access.protected("/me") and not cf_access.protected("/app/home") and not cf_access.protected("/administrator")
    assert not cf_access.enabled()  # no CF_ACCESS_AUD in dev/tests
