"""Settings, GitHub App authorization, and issue pull-request endpoints."""
import hashlib
import os
import re
import secrets
from datetime import timedelta
from typing import Literal

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

import deps
import github_integration as client
import github_models as gh
import models
from routers.issues import issue_or_none
from github_sync import pull_json, sync_installation, workspace_pref

router = APIRouter(tags=["github"])


def browser(ctx):
    if ctx.auth_method == "api_key":
        raise HTTPException(403, "A browser session is required")


def owned_installation(ctx, install_id):
    installation = ctx.db.get(gh.Installation, install_id)
    if installation is None or installation.workspace_id != ctx.workspace.id:
        raise HTTPException(404, "Installation not found")
    return installation


def connect_state(ctx, flow, install_id=None):
    token = secrets.token_urlsafe(32)
    now = models.utcnow()
    ctx.db.query(gh.Authorization).filter(gh.Authorization.expires_at < now).delete()
    ctx.db.add(gh.Authorization(state_hash=hashlib.sha256(token.encode()).hexdigest(),
                                user_id=ctx.user.id, workspace_id=ctx.workspace.id,
                                flow=flow, installation_id=install_id,
                                expires_at=now + timedelta(minutes=15)))
    ctx.db.commit()
    return token


def consume(ctx, state, flows):
    if not state or len(state) > 128:
        raise HTTPException(400, "Invalid GitHub authorization")
    state_hash = hashlib.sha256(state.encode()).hexdigest()
    query = ctx.db.query(gh.Authorization).filter(
        gh.Authorization.state_hash == state_hash, gh.Authorization.flow.in_(flows),
        gh.Authorization.workspace_id == ctx.workspace.id, gh.Authorization.user_id == ctx.user.id,
        gh.Authorization.expires_at > models.utcnow())
    row = query.first()
    if row is None:
        raise HTTPException(400, "GitHub authorization expired or was already used")
    flow, install_id = row.flow, row.installation_id
    if query.delete(synchronize_session=False) != 1:
        raise HTTPException(400, "GitHub authorization was already used")
    ctx.db.commit()
    return flow, install_id


def cipher():
    try:
        return Fernet(os.environ["GITHUB_TOKEN_ENCRYPTION_KEY"].encode())
    except (KeyError, ValueError):
        raise HTTPException(503, "Configure a valid GitHub credential encryption key") from None


def store_account(ctx, identity, response):
    box = cipher()
    account = ctx.db.get(gh.Account, ctx.user.id)
    if account is None:
        account = gh.Account(user_id=ctx.user.id)
        ctx.db.add(account)
    account.github_id = identity["id"]
    account.login = identity["login"]
    account.credential = box.encrypt(response["access_token"].encode()).decode()
    refresh = response.get("refresh_token")
    account.refresh_credential = box.encrypt(refresh.encode()).decode() if refresh else None
    expires = response.get("expires_in")
    account.expires_at = models.utcnow() + timedelta(seconds=int(expires)) if expires else None
    try:
        ctx.db.commit()
    except IntegrityError:
        ctx.db.rollback()
        raise HTTPException(409, "That GitHub account is already connected") from None


async def user_token(ctx):
    account = ctx.db.get(gh.Account, ctx.user.id)
    if account is None:
        raise HTTPException(403, "Connect your personal GitHub account first")
    box = cipher()
    try:
        if not account.expires_at or account.expires_at > models.utcnow() + timedelta(minutes=1):
            return box.decrypt(account.credential.encode()).decode()
        if account.refresh_credential:
            refresh = box.decrypt(account.refresh_credential.encode()).decode()
            result = await client.oauth_token(grant_type="refresh_token", refresh_token=refresh)
            store_account(ctx, {"id": account.github_id, "login": account.login}, result)
            return result["access_token"]
    except (InvalidToken, ValueError, httpx.HTTPError):
        pass
    raise HTTPException(403, "Reconnect your personal GitHub account")


@router.get("/api/github/install/start")
async def start_install(ctx: deps.Context = Depends(deps.require_admin)):
    browser(ctx)
    if not client.configured() or not client.oauth_configured() or not os.getenv("GITHUB_WEBHOOK_SECRET"):
        raise HTTPException(503, "GitHub App, OAuth, webhook secret and token encryption must be configured")
    cipher()
    return RedirectResponse(client.install_url(connect_state(ctx, "install")))


@router.get("/settings/integrations/github/callback", include_in_schema=False)
@router.get("/api/github/install/callback")
async def finish_install(installation_id: int, state: str, ctx: deps.Context = Depends(deps.require_admin)):
    browser(ctx)
    consume(ctx, state, {"install"})
    return RedirectResponse(client.oauth_url(connect_state(ctx, "claim", installation_id)))


@router.get("/api/github/account/start")
async def start_account(ctx: deps.Context = Depends(deps.require_workspace)):
    browser(ctx)
    if not client.oauth_configured():
        raise HTTPException(503, "GitHub account connection is unavailable")
    cipher()
    return RedirectResponse(client.oauth_url(connect_state(ctx, "account")))


@router.get("/api/github/account/callback")
async def finish_account(state: str, code: str = "", ctx: deps.Context = Depends(deps.require_workspace)):
    browser(ctx)
    flow, install_id = consume(ctx, state, {"account", "claim"})
    if flow == "claim" and not ctx.can("admin"):
        raise HTTPException(403, "Only workspace administrators can connect installations")
    try:
        response = await client.oauth_token(code=code, redirect_uri=client.USER_CALLBACK)
        token = response["access_token"]
        identity = await client.request("GET", "/user", token)
        if flow == "claim":
            info = await client.installation_info(install_id)
            if not await client.installation_manager(token, identity, info):
                raise HTTPException(403, "Use the GitHub account owner or a GitHub organization owner")
            install = ctx.db.get(gh.Installation, install_id)
            if install and install.workspace_id != ctx.workspace.id:
                raise HTTPException(409, "GitHub installation is already assigned to a workspace")
            if not install:
                install = gh.Installation(id=install_id, workspace_id=ctx.workspace.id)
                ctx.db.add(install)
            await sync_installation(ctx.db, install)
            ctx.db.commit()
        else:
            store_account(ctx, identity, response)
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, "GitHub authorization or installation sync failed") from None
    except IntegrityError:
        raise HTTPException(409, "GitHub installation is already assigned") from None
    return RedirectResponse(client.FRONTEND + "/?settings=github")


@router.delete("/api/github/account", status_code=204)
async def disconnect_account(ctx: deps.Context = Depends(deps.require_workspace)):
    browser(ctx)
    ctx.db.query(gh.Account).filter_by(user_id=ctx.user.id).delete()
    ctx.db.commit()


@router.get("/api/github/settings")
async def settings(ctx: deps.Context = Depends(deps.require_workspace)):
    account = ctx.db.get(gh.Account, ctx.user.id)
    config = workspace_pref(ctx.db, ctx.workspace.id)
    result = {"configured": client.configured() and client.oauth_configured() and bool(os.getenv("GITHUB_WEBHOOK_SECRET")),
              "oauth_configured": client.oauth_configured(), "backlink_configured": bool(client.PUBLIC_ISSUES),
              "admin": ctx.can("admin"), "personal": {"login": account.login} if account else None,
              "preferences": {"branch_format": config.branch_format, "link_commits": config.link_commits,
                              "backlinks": config.backlinks}, "installations": [], "teams": [], "deliveries": []}
    if not result["admin"]:
        return result
    for install in ctx.db.query(gh.Installation).filter_by(workspace_id=ctx.workspace.id).order_by(gh.Installation.id):
        result["installations"].append({
            "id": install.id, "login": install.login, "type": install.account_type, "status": install.status,
            "permissions": install.permissions,
            "repositories": [{"id": row.id, "name": row.name, "branch": row.default_branch,
                              "private": row.private, "authorized": row.authorized,
                              "enabled": row.enabled, "team_id": row.team_id, "project_id": row.project_id}
                             for row in ctx.db.query(gh.Repository).filter_by(installation_id=install.id).order_by(gh.Repository.name)]})
    for team in ctx.db.query(models.Team).filter_by(workspace_id=ctx.workspace.id).order_by(models.Team.name):
        rule = ctx.db.get(gh.TeamWorkflow, team.id)
        result["teams"].append({"id": team.id, "name": team.name, "statuses": rule.statuses if rule else gh.WORKFLOW,
                                "branches": rule.branches if rule else [],
                                "projects": [{"id": project.id, "name": project.name} for project in team.projects]})
    result["deliveries"] = [{"id": row.guid, "event": row.event, "state": row.state,
                             "attempts": row.attempts, "error": row.error}
                            for row in ctx.db.query(gh.Delivery).filter_by(workspace_id=ctx.workspace.id)
                            .order_by(gh.Delivery.received_at.desc()).limit(20)]
    return result


@router.post("/api/github/installations/{install_id}/refresh", status_code=204)
async def refresh_installation(install_id: int, ctx: deps.Context = Depends(deps.require_admin)):
    install = owned_installation(ctx, install_id)
    if install.status in {"disconnected", "removed"}:
        raise HTTPException(409, "Reconnect this installation first")
    try:
        await sync_installation(ctx.db, install)
        ctx.db.commit()
    except (httpx.HTTPError, RuntimeError):
        raise HTTPException(502, "GitHub repository refresh failed") from None


@router.delete("/api/github/installations/{install_id}", status_code=204)
async def disconnect(install_id: int, ctx: deps.Context = Depends(deps.require_admin)):
    install = owned_installation(ctx, install_id)
    install.status = "disconnected"
    ctx.db.query(gh.Repository).filter_by(installation_id=install_id).update({"enabled": False})
    ctx.db.commit()


class PreferencesUpdate(BaseModel):
    branch_format: str = Field(min_length=1, max_length=150)
    link_commits: bool
    backlinks: bool


@router.put("/api/github/preferences", status_code=204)
async def update_preferences(data: PreferencesUpdate, ctx: deps.Context = Depends(deps.require_admin)):
    template = data.branch_format.strip()
    literals = template.replace("{issue_id}", "id").replace("{title}", "title")
    if "{issue_id}" not in template or not re.fullmatch(r"[a-zA-Z0-9/_-]+", literals) or any(
            not part or part.startswith("-") for part in literals.split("/")):
        raise HTTPException(422, "Use {issue_id}, optional {title}, letters, digits, -, _ and /")
    if data.backlinks and not client.PUBLIC_ISSUES:
        raise HTTPException(422, "Configure the public issue URL before enabling backlinks")
    row = workspace_pref(ctx.db, ctx.workspace.id)
    row.branch_format = template
    row.link_commits = data.link_commits
    row.backlinks = data.backlinks
    ctx.db.add(row)
    ctx.db.commit()


class RepositoryUpdate(BaseModel):
    enabled: bool
    team_id: int | None = None
    project_id: int | None = None


@router.put("/api/github/repositories/{repo_id}", status_code=204)
async def update_repo(repo_id: int, data: RepositoryUpdate, ctx: deps.Context = Depends(deps.require_admin)):
    row = ctx.db.get(gh.Repository, repo_id)
    if row is None or row.installation.workspace_id != ctx.workspace.id:
        raise HTTPException(404, "Repository not found")
    if data.enabled and (not row.authorized or row.installation.status != "active"):
        raise HTTPException(409, "GitHub has not granted access to this repository")
    if data.team_id and ctx.db.query(models.Team).filter_by(id=data.team_id, workspace_id=ctx.workspace.id).first() is None:
        raise HTTPException(422, "Invalid team")
    if data.project_id and (not data.team_id or ctx.db.query(models.Project).filter_by(
            id=data.project_id, team_id=data.team_id).first() is None):
        raise HTTPException(422, "Invalid project")
    row.enabled, row.team_id, row.project_id = data.enabled, data.team_id, data.project_id
    ctx.db.commit()


class WorkflowUpdate(BaseModel):
    statuses: dict[str, str | None]
    branches: list[str] = Field(max_length=30)


@router.put("/api/github/teams/{team_id}/workflow", status_code=204)
async def update_workflow(team_id: int, data: WorkflowUpdate, ctx: deps.Context = Depends(deps.require_admin)):
    if not ctx.db.query(models.Team).filter_by(id=team_id, workspace_id=ctx.workspace.id).first():
        raise HTTPException(404, "Team not found")
    if set(data.statuses) != set(gh.WORKFLOW) or any(
            value and value not in models.STATUSES for value in data.statuses.values()):
        raise HTTPException(422, "Specify a valid Cadence status or disable every stage")
    if any(not value or len(value) > 255 or any(c.isspace() for c in value) for value in data.branches):
        raise HTTPException(422, "Invalid target branch pattern")
    ctx.db.merge(gh.TeamWorkflow(team_id=team_id, statuses=data.statuses, branches=data.branches))
    ctx.db.commit()


@router.post("/api/github/deliveries/{guid}/retry", status_code=204)
async def retry(guid: str, ctx: deps.Context = Depends(deps.require_admin)):
    row = ctx.db.get(gh.Delivery, guid)
    if row is None or row.workspace_id != ctx.workspace.id:
        raise HTTPException(404, "Delivery not found")
    if row.state != "failed" or not row.payload:
        raise HTTPException(409, "Only failed deliveries can be retried")
    row.state, row.attempts, row.error, row.finished_at = "queued", 0, None, None
    row.available_at = models.utcnow()
    ctx.db.commit()


def visible_links(ctx, issue):
    return ctx.db.query(gh.PullLink).join(gh.PullRequest).join(gh.Repository).join(gh.Installation).filter(
        gh.PullLink.issue_id == issue.id, gh.Installation.workspace_id == ctx.workspace.id,
        gh.Installation.status == "active", gh.Repository.authorized.is_(True), gh.Repository.enabled.is_(True),
        or_(gh.Repository.team_id.is_(None), gh.Repository.team_id == issue.team_id),
        or_(gh.Repository.project_id.is_(None), gh.Repository.project_id == issue.project_id))


@router.get("/api/github/issues/{identifier}")
async def issue_diffs(identifier: str, ctx: deps.Context = Depends(deps.require_workspace)):
    issue = issue_or_none(ctx, identifier)
    if not issue:
        raise HTTPException(404, "Issue not found")
    rows = visible_links(ctx, issue).order_by(gh.PullRequest.updated_at.desc()).all()
    available_repos = {link.pull.repository.name.casefold() for link in rows}
    for repo in ctx.db.query(gh.Repository).join(gh.Installation).filter(
            gh.Installation.workspace_id == ctx.workspace.id, gh.Installation.status == "active",
            gh.Repository.enabled.is_(True), gh.Repository.authorized.is_(True),
            or_(gh.Repository.team_id.is_(None), gh.Repository.team_id == issue.team_id),
            or_(gh.Repository.project_id.is_(None), gh.Repository.project_id == issue.project_id)):
        available_repos.add(repo.name.casefold())
    commits = [{"repository": row.repository, "sha": row.sha, "title": row.subject, "url": row.url}
               for row in ctx.db.query(models.GitHubCommit).filter_by(issue_id=issue.id)
               .order_by(models.GitHubCommit.id.desc()).limit(30) if row.repository.casefold() in available_repos]
    return {"pulls": [pull_json(row.pull, row.kind) for row in rows], "commits": commits,
            "branch_format": workspace_pref(ctx.db, ctx.workspace.id).branch_format,
            "can_act": ctx.auth_method != "api_key" and ctx.db.get(gh.Account, ctx.user.id) is not None}


class Review(BaseModel):
    event: Literal["APPROVE", "REQUEST_CHANGES", "COMMENT"]
    body: str = Field(default="", max_length=10000)


class Merge(BaseModel):
    method: Literal["merge", "squash", "rebase"] = "merge"


async def pr_action(ctx, identifier, pull_id, action, data):
    browser(ctx)
    issue = issue_or_none(ctx, identifier)
    link = visible_links(ctx, issue).filter(gh.PullLink.pull_id == pull_id).first() if issue else None
    if link is None:
        raise HTTPException(404, "Pull request not found")
    if link.pull.state != "open":
        raise HTTPException(409, "Only open, non-draft pull requests support this action")
    token = await user_token(ctx)
    path = client.github_repo_path(link.pull.repository.name)
    try:
        repo = await client.request("GET", path, token)
        if repo["id"] != link.pull.repository.github_id or not (repo.get("permissions") or {}).get("push"):
            raise HTTPException(403, "GitHub write access is required for review and merge")
        remote = await client.request("GET", f"{path}/pulls/{link.pull.number}", token)
        if remote.get("state") != "open" or remote.get("draft") or remote["head"]["sha"] != link.pull.head_sha:
            raise HTTPException(409, "The pull request changed on GitHub. Refresh after the next sync")
        if action == "review":
            await client.request("POST", f"{path}/pulls/{link.pull.number}/reviews", token,
                                 data={**data, "commit_id": link.pull.head_sha})
        else:
            merged = await client.request("PUT", f"{path}/pulls/{link.pull.number}/merge", token,
                                          data={**data, "sha": link.pull.head_sha})
            if not merged.get("merged"):
                raise HTTPException(409, "GitHub refused to merge this pull request")
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        raise HTTPException(403 if status in (401, 403, 404) else 409 if status in (405, 409, 422) else 502,
                            "GitHub rejected this action. Check permissions, reviews and branch rules") from None
    except httpx.HTTPError:
        raise HTTPException(502, "Could not reach GitHub") from None


@router.post("/api/github/issues/{identifier}/pulls/{pull_id}/review", status_code=204)
async def review_pr(identifier: str, pull_id: int, data: Review, ctx: deps.Context = Depends(deps.require_workspace)):
    if data.event != "APPROVE" and not data.body.strip():
        raise HTTPException(422, "Add a message for this review")
    await pr_action(ctx, identifier, pull_id, "review", data.model_dump())


@router.put("/api/github/issues/{identifier}/pulls/{pull_id}/merge", status_code=204)
async def merge_pr(identifier: str, pull_id: int, data: Merge, ctx: deps.Context = Depends(deps.require_workspace)):
    await pr_action(ctx, identifier, pull_id, "merge", {"merge_method": data.method})
