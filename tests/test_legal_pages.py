"""Privacy Policy and Terms are public pages (Google sign-in consent screen and store listings link them)."""
from tests.helpers import client


def test_legal_pages_public():
    with client() as c:
        for path, text in (("/privacy", "Privacy Policy"), ("/terms", "Terms of Service")):
            r = c.get(path)
            assert r.status_code == 200 and r.headers["content-type"].startswith("text/html") and text in r.text
            assert "default-src 'none'" in r.headers["content-security-policy"]
        assert c.get("/legal.css").headers["content-type"].startswith("text/css")
