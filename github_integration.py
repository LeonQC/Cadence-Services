"""Small GitHub App client used by the workspace integration."""
import asyncio
import os
import time
from urllib.parse import quote, urlencode, urlsplit

import httpx
from dotenv import load_dotenv
from jose import jwt

load_dotenv()

GITHUB_API = "https://api.github.com"
GITHUB_API_VERSION = "2022-11-28"
GITHUB_APP_ID = os.getenv("GITHUB_APP_ID")
GITHUB_APP_SLUG = os.getenv("GITHUB_APP_SLUG")
GITHUB_PRIVATE_KEY_PATH = os.getenv("GITHUB_PRIVATE_KEY_PATH")
GITHUB_PRIVATE_KEY = os.getenv("GITHUB_PRIVATE_KEY")
GITHUB_SETUP_URL = os.getenv(
    "GITHUB_SETUP_URL",
    "http://localhost:5173/api/github/install/callback")


def configured():
    return bool(GITHUB_APP_ID and GITHUB_APP_SLUG and
                (GITHUB_PRIVATE_KEY_PATH or GITHUB_PRIVATE_KEY))


def _private_key():
    if GITHUB_PRIVATE_KEY:
        return GITHUB_PRIVATE_KEY.replace("\\n", "\n")
    if GITHUB_PRIVATE_KEY_PATH:
        with open(GITHUB_PRIVATE_KEY_PATH, "r", encoding="utf-8") as handle:
            return handle.read()
    raise RuntimeError("GitHub App private key is not configured")


def app_jwt():
    now = int(time.time())
    return jwt.encode(
        {"iat": now - 60, "exp": now + 540, "iss": str(GITHUB_APP_ID)},
        _private_key(), algorithm="RS256")


def install_url(state):
    query = urlencode({"state": state, "redirect_uri": GITHUB_SETUP_URL})
    return f"https://github.com/apps/{GITHUB_APP_SLUG}/installations/new?{query}"


async def installation_token(installation_id, *, repo_id=None, permissions=None):
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {app_jwt()}",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
    }
    scope = {}
    if repo_id is not None:
        scope["repository_ids"] = [repo_id]
    if permissions is not None:
        scope["permissions"] = permissions
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            f"{GITHUB_API}/app/installations/{installation_id}/access_tokens",
            headers=headers, json=scope)
    response.raise_for_status()
    return response.json()["token"]


async def verify_installation(installation_id):
    """Confirm the installation belongs to this GitHub App."""
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {app_jwt()}",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
    }
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(
            f"{GITHUB_API}/app/installations/{installation_id}",
            headers=headers)
    return response.is_success


async def get_repository(installation_id, repository):
    token = await installation_token(installation_id)
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
    }
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(f"{GITHUB_API}/repos/{repository}",
                                    headers=headers)
    response.raise_for_status()
    return response.json()


CLIENT_ID = os.getenv("GITHUB_CLIENT_ID")
USER_CALLBACK = os.getenv("GITHUB_USER_CALLBACK", "http://localhost:5173/api/github/account/callback")
FRONTEND = os.getenv("GITHUB_FRONTEND_URL", "http://localhost:5173").rstrip("/")
PUBLIC_ISSUES = os.getenv("GITHUB_ISSUE_BASE_URL", "").rstrip("/")
if PUBLIC_ISSUES and (urlsplit(PUBLIC_ISSUES).scheme != "https" or not urlsplit(PUBLIC_ISSUES).hostname):
    raise RuntimeError("GITHUB_ISSUE_BASE_URL must be an HTTPS frontend URL")


def github_repo_path(name):
    owner, repo = name.split("/", 1)
    return f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"


async def request(method, path, token, *, params=None, data=None):
    headers = {"Accept": "application/vnd.github+json",
               "Authorization": f"Bearer {token}",
               "X-GitHub-Api-Version": GITHUB_API_VERSION}
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.request(method, GITHUB_API + path, headers=headers,
                                        params=params, json=data)
    response.raise_for_status()
    return response.json() if response.content else None


async def pages(path, token, field=None, **params):
    for page in range(1, 21):
        result = await request("GET", path, token,
                               params={**params, "page": page, "per_page": 100})
        rows = result[field] if field else result
        for item in rows:
            yield item
        if len(rows) < 100:
            return
    raise RuntimeError("GitHub pagination safety limit reached")


async def installation_info(installation_id):
    return await request("GET", f"/app/installations/{installation_id}", app_jwt())


def oauth_configured():
    return bool(CLIENT_ID and os.getenv("GITHUB_CLIENT_SECRET") and
                os.getenv("GITHUB_TOKEN_ENCRYPTION_KEY"))


def oauth_url(state):
    return "https://github.com/login/oauth/authorize?" + urlencode(
        {"client_id": CLIENT_ID, "redirect_uri": USER_CALLBACK, "state": state})


async def oauth_token(**params):
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post("https://github.com/login/oauth/access_token",
            headers={"Accept": "application/json"}, data={
                "client_id": CLIENT_ID, "client_secret": os.environ["GITHUB_CLIENT_SECRET"], **params})
    response.raise_for_status()
    result = response.json()
    if not result.get("access_token"):
        raise ValueError("GitHub authorization was declined or expired")
    return result


async def installation_manager(token, identity, installation):
    target = installation["account"]
    if target["type"] == "User":
        return identity["id"] == target["id"]
    if target["type"] != "Organization":
        return False
    path = "/user/memberships/orgs/" + quote(target["login"], safe="")
    try:
        membership = await request("GET", path, token)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (403, 404):
            return False
        raise
    return membership.get("state") == "active" and membership.get("role") == "admin"


async def pull_snapshot(token, path):
    pull = await request("GET", path, token)
    sha = quote(pull["head"]["sha"], safe="")
    repo_path = path.split("/pulls/", 1)[0]
    async def collect(url, field=None):
        return [row async for row in pages(url, token, field)]

    reviews, statuses, checks = await asyncio.gather(
        collect(path + "/reviews"),
        request("GET", f"{repo_path}/commits/{sha}/status", token),
        collect(f"{repo_path}/commits/{sha}/check-runs", "check_runs", filter="latest"),
    )
    latest = {}
    author_id = (pull.get("user") or {}).get("id")
    for review in sorted(reviews, key=lambda row: row["id"]):
        reviewer = (review.get("user") or {}).get("id")
        state = review["state"]
        if not reviewer or reviewer == author_id:
            continue
        if review.get("author_association") not in {"OWNER", "MEMBER", "COLLABORATOR"}:
            continue
        if state == "DISMISSED":
            latest.pop(reviewer, None)
        elif state in {"APPROVED", "CHANGES_REQUESTED"} and review.get("commit_id") == pull["head"]["sha"]:
            latest[reviewer] = state
    review_state = ("changes_requested" if "CHANGES_REQUESTED" in latest.values() else
                    "approved" if "APPROVED" in latest.values() else "pending")
    if pull.get("node_id"):
        result = await request("POST", "/graphql", token, data={
            "query": "query($id: ID!) { node(id: $id) { ... on PullRequest { reviewDecision } } }",
            "variables": {"id": pull["node_id"]},
        })
        decision = ((result.get("data") or {}).get("node") or {}).get("reviewDecision")
        review_state = {"APPROVED": "approved", "REVIEW_REQUIRED": "pending",
                        "CHANGES_REQUESTED": "changes_requested"}.get(decision, review_state)

    check_states = {row.get("conclusion") if row.get("status") == "completed" else "pending"
                    for row in checks}
    if statuses.get("total_count"):
        check_states.add(statuses.get("state"))
    ci = ("failing" if check_states.intersection({"error", "failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"}) else
          "pending" if "pending" in check_states else "passing" if check_states else "unknown")
    return pull, review_state, ci
