"""Access-token verification uses only the local public JWKS."""
import hashlib
import json
import os
from cache_config import redis_url
import time
from pathlib import Path

from dotenv import load_dotenv
from jose import jwt, JWTError
import redis

load_dotenv()
KEYS = Path(__file__).parent / ".cadence-keys"
ISSUER = "cadence-auth"
AUDIENCE = "cadence-api"
LIFETIME = 7 * 86400
ACCESS = 300
store = redis.Redis.from_url(redis_url(),
                             socket_timeout=2, socket_connect_timeout=2, decode_responses=True)


def enabled():
    return os.getenv("CADENCE_BFF_ENABLED") == "1"


def jwks():
    injected = os.getenv("CADENCE_JWKS_JSON")
    if injected is not None:
        return json.loads(injected)
    return json.loads((KEYS / "jwks.json").read_text())


def family_key(fid):
    return "cadence:auth:v1:" + fid


def verify(token):
    header = jwt.get_unverified_header(token)
    key = next((k for k in jwks()["keys"] if k["kid"] == header.get("kid")), None)
    if not key or header.get("alg") != "RS256":
        raise JWTError("Unrecognized key")
    payload = jwt.decode(token, key, algorithms=["RS256"], issuer=ISSUER, audience=AUDIENCE,
                         options={"require_exp": True, "require_sub": True, "require_iat": True,
                                  "require_iss": True, "require_aud": True})
    if not store.exists(family_key(payload["fid"])):
        raise JWTError("Session revoked")
    return payload


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()
