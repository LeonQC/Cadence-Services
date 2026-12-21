"""Internal password and Google authentication plus rotating refresh families."""
import hmac
import os
import secrets
import time
from http.cookies import SimpleCookie

from fastapi import FastAPI, HTTPException, Request, Response, Depends
from fastapi.responses import JSONResponse
from jose import jwt, JWTError
from redis.exceptions import RedisError

import identity_tokens as tokens
import models
import deps
from database import SessionLocal
from routers import auth

import cadence_metrics
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
cadence_metrics.install(app)
app.include_router(auth.router)
if auth.AUTH_ONLY:
    import auth_settings
    app.include_router(auth_settings.router)
    PROFILE_KEY = os.environ["CADENCE_PROFILE_KEY"]
    if len(PROFILE_KEY) < 32:
        raise RuntimeError("Missing identity profile key")
def signing_key():
    value = os.getenv("CADENCE_SIGNING_PEM")
    if value is None:
        return (tokens.KEYS / "signing.pem").read_bytes()
    if not value.strip():
        raise RuntimeError("Empty signing key")
    return value.encode()


PRIVATE = signing_key()
KID = tokens.jwks()["keys"][0]["kid"]
INTERNAL = os.environ["CADENCE_INTERNAL_KEY"]
if len(INTERNAL) < 32:
    raise RuntimeError("Missing internal credential")


def issue(claims, fid, refresh, expires):
    now = int(time.time())
    data = {k: claims[k] for k in ("sub", "id", "tv", "amr")}
    data.update(fid=fid, jti=secrets.token_hex(16), iss=tokens.ISSUER, aud=tokens.AUDIENCE,
                iat=now, exp=min(now + tokens.ACCESS, expires))
    access = jwt.encode(data, PRIVATE, algorithm="RS256", headers={"kid": KID})
    return {"access": access, "refresh": refresh, "expires": expires, "until": data["exp"]}


def new_refresh(fid):
    body = fid + "." + secrets.token_urlsafe(32)
    return body + "." + hmac.digest(INTERNAL.encode(), body.encode(), "sha256").hex()


def start(claims):
    fid = secrets.token_hex(24)
    refresh = new_refresh(fid)
    expires = int(time.time()) + tokens.LIFETIME
    pair = issue(claims, fid, refresh, expires)
    with tokens.store.pipeline() as pipe:
        pipe.hset(tokens.family_key(fid), mapping={"hash": tokens.digest(refresh), "uid": claims["id"],
                  "tv": claims["tv"], "amr": claims["amr"], "expires": expires})
        pipe.expireat(tokens.family_key(fid), expires)
        pipe.execute()
    return pair


def family(refresh):
    parts = refresh.split(".")
    if len(parts) != 3 or not hmac.compare_digest(
            hmac.digest(INTERNAL.encode(), ".".join(parts[:2]).encode(), "sha256").hex().encode(),
            parts[2].encode()):
        raise HTTPException(401, "Invalid session")
    return parts[0]


ROTATE = """
local current = redis.call('HGET', KEYS[1], 'hash')
if not current then return 0 end
if current ~= ARGV[1] then
  redis.call('DEL', KEYS[1])
  return 0
end
redis.call('HSET', KEYS[1], 'hash', ARGV[2])
return 1
"""


@app.get("/.well-known/jwks.json")
def keys():
    return tokens.jwks()


@app.middleware("http")
async def internal_only(request: Request, call_next):
    if request.url.path == "/.well-known/jwks.json":
        return await call_next(request)
    if auth.AUTH_ONLY and request.url.path == "/internal/profile":
        valid = hmac.compare_digest(request.headers.get("x-cadence-profile", "").encode(), PROFILE_KEY.encode())
    else:
        valid = hmac.compare_digest(request.headers.get("x-cadence-internal", "").encode(), INTERNAL.encode())
    if not valid:
        return JSONResponse({"detail": "Unauthorized"}, 401)
    try:
        response = await call_next(request)
        # Reuse the existing provider handlers. Their transient login cookie never leaves Auth.
        for raw in response.headers.getlist("set-cookie"):
            cookie = SimpleCookie(raw)
            if "access_token" in cookie and cookie["access_token"].value:
                claims = jwt.decode(cookie["access_token"].value, auth.SECRET_KEY, algorithms=["HS256"])
                pair = start(claims)
                for field, value in pair.items():
                    response.headers["x-session-" + field] = str(value)
        response.raw_headers = [(k, v) for k, v in response.raw_headers
                                if not (k == b"set-cookie" and v.startswith(b"access_token="))]
        response.headers["cache-control"] = "no-store"
        return response
    except RedisError:
        return JSONResponse({"detail": "Session store unavailable"}, 503)


@app.post("/internal/refresh")
def rotate(data: dict):
    old = data.get("refresh", "")
    fid = family(old)
    key = tokens.family_key(fid)
    row = tokens.store.hgetall(key)
    if not row:
        raise HTTPException(401, "Expired session")
    with SessionLocal() as db:
        user = db.get(models.Users, int(row["uid"]))
        if not user or not user.is_active or (user.token_version or 0) != int(row["tv"]):
            tokens.store.delete(key)
            raise HTTPException(401, "Session revoked")
        claims = dict(sub=user.username, id=user.id, tv=int(row["tv"]), amr=row["amr"])
    fresh = new_refresh(fid)
    if not tokens.store.eval(ROTATE, 1, key, tokens.digest(old), tokens.digest(fresh)):
        raise HTTPException(401, "Session revoked")
    return issue(claims, fid, fresh, int(row["expires"]))


@app.post("/internal/revoke")
def revoke(data: dict):
    tokens.store.delete(tokens.family_key(family(data["refresh"])))
    return {"ok": True}

@app.post("/api/settings/security/sessions")
async def clear_other_sessions(response: Response, who: dict = Depends(deps.identity),
                               db=Depends(deps.get_db)):
    user = db.query(models.Users).filter_by(id=who["id"]).with_for_update().one()
    user.token_version = (user.token_version or 0) + 1
    db.commit()
    token = auth.create_access_token(user.username, user.id, token_version=user.token_version, method=who["method"])
    response.set_cookie("access_token", token, httponly=True)
    return {"message": "Other sessions cleared"}


@app.exception_handler(deps.NotAuthenticated)
async def unauthorized(request, exc):
    return JSONResponse({"detail": "Not authenticated"}, 401)


@app.exception_handler(deps.Forbidden)
@app.exception_handler(deps.NoWorkspace)
async def forbidden(request, exc):
    return JSONResponse({"detail": "Access denied"}, 403)
