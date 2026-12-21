"""Same-origin browser facade. Only opaque session IDs cross the browser boundary."""
import json
import os
import secrets
import time

from cryptography.fernet import Fernet, InvalidToken
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
import httpx
from redis.exceptions import RedisError
from starlette.concurrency import run_in_threadpool

from identity_tokens import store, digest, LIFETIME

import cadence_metrics
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
cadence_metrics.install(app)
CONTAINER = os.getenv("CADENCE_CONTAINER") == "1"
AUTH = "http://auth:8201" if CONTAINER else "http://127.0.0.1:8201"
API = "http://api:8000" if CONTAINER else "http://127.0.0.1:8000"
ORIGIN = os.getenv("FRONTEND_URL", "http://localhost:5173").rstrip("/")
SECURE = ORIGIN.startswith("https://")
COOKIE = "__Host-cadence" if SECURE else "cadence_sid"
BOX = Fernet(os.environ["CADENCE_SESSION_KEY"].encode())
PRIVATE = {"x-cadence-internal": os.environ["CADENCE_INTERNAL_KEY"]}
AUTH_PATHS = {"/auth/token", "/auth/create/user", "/auth/google", "/auth/google/link",
              "/auth/google/callback", "/api/settings/security/sessions"}


def key(sid):
    return "cadence:bff:v1:" + digest(sid)


def save(sid, pair, *, existing=False):
    return store.set(key(sid), BOX.encrypt(json.dumps(pair).encode()).decode(),
                     exat=int(pair["expires"]), xx=existing)


def session(sid, revoke=False):
    if not sid:
        return None
    name = key(sid)
    with store.lock(name + ":lock", timeout=20, blocking_timeout=10):
        raw = store.get(name)
        if not raw:
            return None
        try:
            pair = json.loads(BOX.decrypt(raw.encode()))
        except InvalidToken:
            store.delete(name)
            return None
        if revoke or int(pair["until"]) <= time.time() + 30:
            target = "/internal/revoke" if revoke else "/internal/refresh"
            res = httpx.post(AUTH + target, headers=PRIVATE, json={"refresh": pair["refresh"]},
                             timeout=6, trust_env=False)
            if res.status_code == 401:
                store.delete(name)
                return None
            res.raise_for_status()
            if revoke:
                store.delete(name)
                return None
            pair = res.json()
            if not save(sid, pair, existing=True):
                return None
        return pair["access"]


@app.exception_handler(RedisError)
@app.exception_handler(httpx.HTTPError)
async def unavailable(request, exc):
    return JSONResponse({"detail": "Session or upstream service unavailable"}, 503)


@app.get("/health/live", include_in_schema=False)
async def liveness():
    return {"status": "ok"}


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy(path: str, request: Request):
    route = "/" + path
    if request.method != "GET":
        if request.headers.get("origin") != ORIGIN or request.headers.get("x-cadence-csrf") != "1":
            raise HTTPException(403, "Use the same-origin Cadence client")
    sid = request.cookies.get(COOKIE)
    if route == "/auth/logout" and request.method == "POST":
        await run_in_threadpool(session, sid, True)
        result = JSONResponse({"ok": True})
        result.delete_cookie(COOKIE, secure=SECURE, httponly=True)
        result.delete_cookie("access_token")
        return result
    internal = route in AUTH_PATHS
    if os.getenv("CADENCE_SPLIT_AUTH") == "1" and (request.method, route.rstrip("/")) in {
        ("PATCH", "/api/settings/profile"),
        ("POST", "/api/settings/security/password"),
        ("DELETE", "/api/settings/accounts/google"),
    }:
        internal = True
    if not internal and not (route.startswith(("/api/", "/invite/")) or route == "/settings/integrations/github/callback"):
        raise HTTPException(404)
    headers = dict(PRIVATE) if internal else {}
    if "content-type" in request.headers:
        headers["content-type"] = request.headers["content-type"]
    if route not in {"/auth/token", "/auth/create/user", "/auth/google"}:
        access = await run_in_threadpool(session, sid)
        if access:
            headers["authorization"] = "Bearer " + access
    if route in {"/api/github/account/callback", "/api/github/install/callback",
                 "/settings/integrations/github/callback"} and "authorization" not in headers:
        raise HTTPException(401, "Sign in before connecting GitHub")
    cookies = {k: v for k, v in request.cookies.items() if k in {"oauth_state", "active_workspace"}}
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 11 * 1024 * 1024:
            raise HTTPException(413)
    # Keep the destination fixed. Never forward browser Authorization or internal headers.
    base = AUTH if internal else API
    url = httpx.URL(base).copy_with(raw_path=request.scope["raw_path"]).copy_with(query=request.scope["query_string"] or None)
    async with httpx.AsyncClient(trust_env=False, cookies=cookies, timeout=125) as client:
        upstream = await client.request(request.method, url, headers=headers, content=bytes(body))
    allowed = {"content-type", "content-disposition", "content-security-policy", "x-content-type-options",
               "location", "x-trace-id", "retry-after"}
    result = Response(upstream.content, status_code=upstream.status_code,
                      headers={k: v for k, v in upstream.headers.items() if k in allowed})
    result.headers["cache-control"] = "private, no-store"
    for cookie in upstream.headers.get_list("set-cookie"):
        if cookie.startswith(("oauth_state=", "active_workspace=")):
            result.headers.append("set-cookie", cookie)
    if internal and "x-session-access" in upstream.headers:
        pair = {k: upstream.headers["x-session-" + k] for k in ("access", "refresh", "expires", "until")}
        await run_in_threadpool(session, sid, True)
        new_sid = secrets.token_urlsafe(32)
        await run_in_threadpool(save, new_sid, pair)
        result.set_cookie(COOKIE, new_sid, httponly=True, secure=SECURE, samesite="lax", max_age=LIFETIME)
        result.delete_cookie("access_token")
    return result
