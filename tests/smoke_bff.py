"""Use local Redis, isolated key prefixes, SQLite and in-process ASGI transports."""
import os
import sys
import secrets
import json
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path.cwd()))
os.environ["TODOAPP_DATABASE_URL"] = "sqlite://"
os.environ["CADENCE_BFF_ENABLED"] = "1"
from cryptography.fernet import Fernet
os.environ["CADENCE_INTERNAL_KEY"] = secrets.token_hex(32)
os.environ["CADENCE_SESSION_KEY"] = Fernet.generate_key().decode()
os.environ["SECRET_KEY"] = secrets.token_hex(32)
os.environ["REDIS_URL"] = "redis://127.0.0.1:6379/0"
os.environ["FRONTEND_URL"] = "http://localhost:5173"

from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from fastapi.testclient import TestClient
import httpx
import database

database.engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
database.SessionLocal.configure(bind=database.engine)
import main
import auth_service
import web_bff as bff
import identity_tokens as tokens
from jose import jwt

prefix = "cadence:test:" + secrets.token_hex(16) + ":"
tokens.family_key = lambda fid: prefix + "family:" + fid
bff.key = lambda sid: prefix + "sid:" + tokens.digest(sid)
original = httpx.AsyncClient
auth = TestClient(auth_service.app)
browser = TestClient(bff.app)
core = TestClient(main.app)
headers = {"Origin": bff.ORIGIN, "X-Cadence-CSRF": "1"}
login = {"username": "demo", "password": secrets.token_hex(10)}


class LocalClient(original):
    async def request(self, method, url, **kwargs):
        if str(url) == auth_service.auth.GOOGLE_TOKEN_URL:
            return httpx.Response(200, json={"id_token":"test"}, request=httpx.Request("POST", url))
        app = auth_service.app if url.port == 8201 else main.app
        async with original(transport=httpx.ASGITransport(app=app), cookies=self.cookies) as client:
            return await client.request(method, url, **kwargs)


def internal(url, **kw):
    return auth.post(url, json=kw["json"], headers=kw["headers"])


def pair():
    raw = tokens.store.get(bff.key(browser.cookies[bff.COOKIE]))
    return json.loads(bff.BOX.decrypt(raw.encode()))


def sign_in():
    response = browser.post("/auth/token", data=login, headers=headers)
    assert response.status_code == 200 and response.json() is True
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "access_token" not in browser.cookies and not any(k.startswith("x-session-") for k in response.headers)
    assert browser.get("/api/me").status_code == 200
    assert jwt.get_unverified_header(pair()["access"])["alg"] == "RS256"


def check():
    assert auth.post("/auth/token", data=login).status_code == 401
    assert "d" not in auth.get("/.well-known/jwks.json").json()["keys"][0]
    assert browser.post("/auth/token", data=login).status_code == 403
    assert browser.post("/auth/token", data=login, headers={**headers,"Origin":"https://example.org"}).status_code == 403
    assert browser.get("/api/me").status_code == 401
    assert core.post("/auth/token", data=login).status_code == 404
    created = browser.post("/auth/create/user", json=dict(**login, first_name="Test", last_name="User",
                           email="demo@example.org"), headers=headers)
    assert created.status_code == 200, created.status_code
    sign_in()
    old = pair()
    bff.save(browser.cookies[bff.COOKIE], dict(old, until=0))
    from concurrent.futures import ThreadPoolExecutor
    sid = browser.cookies[bff.COOKIE]
    with ThreadPoolExecutor(max_workers=4) as pool:
        access = list(pool.map(bff.session, [sid] * 4))
    assert len(set(access)) == 1 and access[0] == pair()["access"]
    assert browser.get("/api/me").status_code == 200
    assert pair()["refresh"] != old["refresh"]
    assert core.get("/api/me", headers={"Authorization": "Bearer " + access[0] + "bad"}).status_code == 401
    print("PASS concurrent renewal and invalid signature rejection")
    replay = auth.post("/internal/refresh", headers=bff.PRIVATE, json={"refresh": old["refresh"]})
    assert replay.status_code == 401
    assert browser.get("/api/me").status_code == 401
    sign_in()
    current = pair()
    assert browser.post("/api/settings/security/sessions", headers=headers).status_code == 200
    assert browser.get("/api/me").status_code == 200
    assert core.get("/api/me", headers={"Authorization":"Bearer "+current["access"]}).status_code == 401
    current = pair()
    assert browser.post("/auth/logout", headers=headers).status_code == 200
    assert bff.COOKIE not in browser.cookies
    assert browser.get("/api/me").status_code == 401
    assert core.get("/api/me", headers={"Authorization":"Bearer "+current["access"]}).status_code == 401
    from urllib.parse import urlsplit, parse_qs
    provider = auth_service.auth
    with patch.object(provider, "GOOGLE_CLIENT_ID", "test"), patch.object(provider, "GOOGLE_CLIENT_SECRET", "test"), (
        patch.object(provider.google_id_token, "verify_oauth2_token",
                     return_value={"sub":"test-oidc","email":"demo@example.org","email_verified":True})
    ):
        redirect = browser.get("/auth/google", follow_redirects=False)
        state = parse_qs(urlsplit(redirect.headers["location"]).query)["state"][0]
        bad = browser.get("/auth/google/callback?code=x&state=wrong", follow_redirects=False)
        assert bff.COOKIE not in browser.cookies and "auth_error" in bad.headers["location"]
        redirect = browser.get("/auth/google", follow_redirects=False)
        state = parse_qs(urlsplit(redirect.headers["location"]).query)["state"][0]
        redirect = core.get("/auth/google/callback", params={"code":"fixture","state":state}, follow_redirects=False)
        assert redirect.headers["location"].startswith(bff.ORIGIN + "/auth/google/callback?")
        target = urlsplit(redirect.headers["location"])
        back = browser.get(target.path + "?" + target.query, follow_redirects=False)
        assert back.status_code == 302 and browser.get("/api/me").status_code == 200
        assert tokens.verify(pair()["access"])["amr"] == "google"
        assert browser.post("/auth/logout", headers=headers).status_code == 200
    print("PASS simulated Google login and rejected mismatched state")
    print("PASS signup, CSRF, password, opaque cookies, RS256, refresh, replay, clear sessions, logout")


if __name__ == "__main__":
    try:
        with patch.object(httpx, "AsyncClient", LocalClient), patch.object(httpx, "post", internal):
            check()
    finally:
        for k in tokens.store.scan_iter(prefix + "*"):
            tokens.store.delete(k)
