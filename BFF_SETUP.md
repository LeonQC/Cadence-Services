# Cadence browser sessions

Use http://localhost:5173. The Vite development proxy routes /api, /auth,
 /settings and /invite to the browser backend on 8200. Business API remains on
8000 and the private authentication server listens on 8201. API keys and
signed GitHub webhook endpoints can still use the business API directly.
Using a different browser origin requires a matching FRONTEND_URL and OAuth
configuration. Keep localhost consistent across redirects.

## Local Windows startup

Run these from Cadence-Services. On a fresh install configure the existing
SECRET_KEY, OAUTH_TOKEN_ENCRYPTION_KEY and database settings first.
Use the normal backend requirements including redis, python-jose with
cryptography, python-multipart, bcrypt, httpx and python-dotenv.

    docker start redis cadence-pgvector
    python -B init_identity.py
    .\web-services.ps1 start
    .\web-services.ps1 status

Run init_identity only for initial setup. It creates missing keys and
adds missing settings without replacing existing values. Confirm
CADENCE_BFF_ENABLED=1. The local .env and .cadence-keys directory are ignored.
Protect them from sharing or syncing. The key file is unencrypted on disk.
Keep the signing key exclusive to Auth when deploying to separate hosts.
Distribute the public jwks.json file to API instances before rotating keys.
The API verifies against that pinned local public file. The public endpoint is
http://127.0.0.1:8201/.well-known/jwks.json.

From Cadence-UI run npm.cmd run dev. Restart Vite after proxy changes.
Log out via POST /auth/logout. Old browser access cookies no longer sign in.
Cookies are host-only, HttpOnly, SameSite=Lax. Secure is enabled on HTTPS.
Unsafe methods require a matching Origin and the X-Cadence-CSRF custom header.
Do not enable permissive CORS on the browser backend. The original Google
callback at http://localhost:8000/auth/google/callback redirects to the
frontend origin. The provider still uses the original redirect URI.

To stop the three Python services launched by the helper use

    .\web-services.ps1 stop

Alternatively run each in a separate foreground terminal and use Ctrl+C.

    python -m uvicorn main:app --host 127.0.0.1 --port 8000 --no-access-log
    python -m uvicorn auth_service:app --host 127.0.0.1 --port 8201 --no-access-log
    python -m uvicorn web_bff:app --host 127.0.0.1 --port 8200 --no-access-log

## Session lifecycle

The browser has an opaque cadence_sid and may have workspace and OAuth state
cookies. Redis holds encrypted session data and separate refresh-family hashes.
RS256 access tokens last five minutes. Renewal starts during the final 30 seconds.
Refresh rotation does not extend the absolute seven-day lifetime. Redis locks
serialize renewals. Reuse of an old signed refresh token invalidates the family.
The business API also checks the active user and token version. Redis availability
is required for these sessions. Restarting Redis without persistence signs users out.

The identity and business processes still share the Users table, provisioning
and local environment. Splitting identity persistence and moving secrets to a
managed store remain deployment tasks. Keep all three ports private outside
development. The local HTTP setup is intended for loopback only.

## Verification

    python -B tests/smoke_bff.py

The suite uses temporary SQLite, a random Redis key prefix, in-process ASGI
transports and simulated Google responses. It needs local Redis and initialized
keys. It does not contact Google or create users in the business database.
