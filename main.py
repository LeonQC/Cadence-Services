import asyncio
from contextlib import asynccontextmanager, suppress

import os

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

import deps
import redis_cache
import github_queue
from migrate_github_workflow import migrate
from routers import api, auth, documents, github_api, github_webhooks, knowledge


@asynccontextmanager
async def lifespan(app: FastAPI):
    if await redis_cache.ping():
        print("Redis connected", flush=True)
    else:
        print("Redis unavailable - running without cache", flush=True)
    worker = asyncio.create_task(github_queue.serve())
    try:
        yield
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker
        await redis_cache.close()


import cadence_metrics
app = FastAPI(lifespan=lifespan)
cadence_metrics.install(app)


@app.get("/health/live", include_in_schema=False)
def liveness():
    return {"status": "ok"}


app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin.strip() for origin in os.getenv(
        "TODOAPP_CORS_ORIGINS", "http://localhost:5173").split(",") if origin.strip()],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

if os.getenv("CADENCE_EXTERNAL_MIGRATIONS") != "1":
    migrate()

import identity_tokens
from fastapi.responses import RedirectResponse

if not identity_tokens.enabled():
    app.include_router(auth.router)
else:
    @app.middleware("http")
    async def legacy_callbacks(request, call_next):
        path = request.url.path
        if request.method == "GET" and (path == "/auth/google/callback" or
            (not request.headers.get("authorization") and path in {
                "/settings/integrations/github/callback", "/api/github/account/callback",
                "/api/github/install/callback"})):
            return RedirectResponse(auth.FRONTEND_URL + path + "?" + request.url.query,
                                    status_code=302, headers={"Cache-Control": "no-store"})
        return await call_next(request)

app.include_router(github_webhooks.router)
app.include_router(github_api.router)
from routers import agent, comment_files, issue_reactions
if os.getenv("CADENCE_RETRIEVAL_SPLIT") == "1":
    import retrieval_events
    app.include_router(retrieval_events.router)
from routers import reports
app.include_router(reports.router)
app.include_router(agent.router)
app.include_router(comment_files.router)
app.include_router(issue_reactions.router)
app.include_router(api.router)
app.include_router(documents.router)
app.include_router(knowledge.router)


# The dependencies in deps.py raise instead of returning an error response, so
# a route can never carry on past a failed check. Turning those into responses
# happens once, here.

def _is_api_client(request: Request):
    """API-key callers want a status code; browsers want somewhere to go."""
    return (request.headers.get("Authorization", "").startswith("Bearer ")
            or request.url.path.startswith("/api/"))


@app.exception_handler(deps.NotAuthenticated)
async def handle_not_authenticated(request: Request, exc: deps.NotAuthenticated):
    return JSONResponse({"detail": "Not authenticated"}, status_code=401)


@app.exception_handler(deps.NoWorkspace)
async def handle_no_workspace(request: Request, exc: deps.NoWorkspace):
    return JSONResponse({"detail": "Account has no workspace"}, status_code=409)


@app.exception_handler(deps.Forbidden)
async def handle_forbidden(request: Request, exc: deps.Forbidden):
    return JSONResponse({"detail": exc.detail}, status_code=403)
