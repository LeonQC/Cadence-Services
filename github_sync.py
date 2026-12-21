"""Sync GitHub metadata, resolve issue links, and apply team workflow rules."""
import re
from fnmatch import fnmatchcase
from urllib.parse import urlencode

import github_integration as client
import github_models as gh
import models
from provisioning import TEAM_KEY_MAX
from database import SessionLocal

IDENTIFIER = rf"[A-Z0-9]{{1,{TEAM_KEY_MAX}}}-[0-9]{{1,10}}(?![A-Z0-9])"
ID = re.compile(rf"(?<![A-Z0-9])({IDENTIFIER})", re.I)
KEYWORDS = re.compile(
    r"\b(fix(?:es|ed)?|clos(?:e|es|ed)|resolv(?:e|es|ed)|completes?|"
    r"part of|related to|refs?|references?|contributes? to)\s*:?\s*"
    rf"({IDENTIFIER}(?:[ \t]*(?:,|&|and)[ \t]*{IDENTIFIER})*)", re.I)
CONTRIBUTES = {"part of", "related to", "ref", "refs", "reference", "references",
               "contribute to", "contributes to"}


def identifiers(text):
    return {match.upper() for match in ID.findall(text or "")}


def references(title, branch, description):
    result = dict.fromkeys(identifiers(title) | identifiers(branch), "completes")
    explicit = {}
    # Managed backlinks live in a comment, so they never influence this parser.
    for keyword, values in KEYWORDS.findall(description or ""):
        kind = "contributes" if keyword.lower() in CONTRIBUTES else "completes"
        for value in identifiers(values):
            if explicit.get(value) != "completes":
                explicit[value] = kind
    result.update(explicit)
    return result


def workspace_pref(db, workspace_id):
    return db.get(gh.Preferences, workspace_id) or gh.Preferences(
        workspace_id=workspace_id, branch_format=gh.DEFAULT_FORMAT, link_commits=True, backlinks=False)


def eligible_issues(db, repo, refs):
    pairs = {tuple(item.rsplit("-", 1)): item for item in refs}
    numbers = {int(number) for _, number in pairs if int(number) <= 2_147_483_647}
    if not numbers:
        return {}
    query = db.query(models.Todos).join(models.Team).filter(
        models.Team.workspace_id == repo.installation.workspace_id,
        models.Team.key.in_({key for key, _ in pairs}),
        models.Todos.number.in_(numbers))
    if repo.team_id:
        query = query.filter(models.Todos.team_id == repo.team_id)
    if repo.project_id:
        query = query.filter(models.Todos.project_id == repo.project_id)
    return {issue.identifier: issue for issue in query
            if issue.identifier in refs}


async def sync_installation(db, installation):
    info = await client.installation_info(installation.id)
    account = info["account"]
    installation.login = account["login"]
    installation.account_type = account["type"]
    installation.permissions = info.get("permissions") or {}
    installation.status = "suspended" if info.get("suspended_at") else "active"
    if installation.status != "active":
        return
    token = await client.installation_token(installation.id, permissions={"metadata": "read"})
    payload = [item async for item in client.pages("/installation/repositories", token, "repositories")]
    existing = {row.github_id: row for row in db.query(gh.Repository)
                .filter_by(installation_id=installation.id)}
    for row in existing.values():
        row.authorized = False
    for data in payload:
        row = existing.get(data["id"])
        if row is None:
            row = gh.Repository(installation_id=installation.id, github_id=data["id"])
            db.add(row)
        row.authorized = True
        row.name = data["full_name"]
        row.default_branch = data.get("default_branch") or "main"
        row.private = data.get("private", True)
        if installation.legacy_target and row.name.casefold() == installation.legacy_target.casefold():
            row.enabled = True
            installation.legacy_target = None


def rule_matches(branch, patterns, default_branch):
    return any(fnmatchcase(branch, pattern) for pattern in (patterns or [default_branch]))


def workflow(db, issue, branch=False):
    if issue.status in {"done", "canceled"}:
        return
    # Lock one issue at a time, after network reads, so concurrent repo events
    # cannot each decide completion against a stale issue/link snapshot.
    db.refresh(issue, with_for_update=True)
    if issue.status in {"done", "canceled"}:
        return
    team_rule = db.get(gh.TeamWorkflow, issue.team_id)
    statuses = team_rule.statuses if team_rule else gh.WORKFLOW
    patterns = team_rule.branches if team_rule else []
    pulls = [link.pull for link in db.query(gh.PullLink).filter_by(issue_id=issue.id, kind="completes")
             if link.pull.repository.enabled and link.pull.repository.authorized
             and link.pull.repository.installation.status == "active"
             and link.pull.repository.installation.workspace_id == issue.team.workspace_id
             and link.pull.repository.team_id in (None, issue.team_id)
             and link.pull.repository.project_id in (None, issue.project_id)
             and rule_matches(link.pull.base_branch, patterns, link.pull.repository.default_branch)]
    opened = [pull for pull in pulls if pull.state in {"draft", "open"}]
    if pulls and all(pull.state == "merged" for pull in pulls):
        milestone = "merged"
    elif opened:
        open_reviews = [pull for pull in opened if pull.state == "open"]
        if len(open_reviews) == len(opened) and all(pull.review == "approved" for pull in open_reviews):
            milestone = "approved"
        else:
            milestone = "review" if open_reviews else "draft"
    elif branch and not pulls and issue.status not in {"in_review", "ready_to_merge"}:
        milestone = "branch"
    else:
        return
    target = statuses.get(milestone)
    if target and target != issue.status:
        issue.changes.append(models.IssueChange(
            field="status", previous_value=issue.status, current_value=target))
        models.set_status(issue, target)


def save_pull(db, repo, data, review, ci):
    number = data["number"]
    row = db.query(gh.PullRequest).filter_by(repository_id=repo.id, number=number).first()
    if row is None:
        row = gh.PullRequest(repository_id=repo.id, number=number)
        db.add(row)
    row.title = data["title"]
    row.head_branch = data["head"]["ref"]
    row.head_sha = data["head"]["sha"]
    row.base_branch = data["base"]["ref"]
    row.state = ("merged" if data.get("merged") else "closed" if data["state"] == "closed"
                 else "draft" if data.get("draft") else "open")
    row.review, row.checks = review, ci
    row.changed_files = data.get("changed_files")
    row.additions, row.deletions = data.get("additions"), data.get("deletions")
    row.updated_at = models.utcnow()
    db.flush()
    refs = references(row.title, row.head_branch, data.get("body"))
    issues = eligible_issues(db, repo, refs)
    old = {link.issue_id: link for link in db.query(gh.PullLink).filter_by(pull_id=row.id)}
    changed = set(old)
    for identifier, issue in issues.items():
        link = old.pop(issue.id, None)
        if link is None:
            link = gh.PullLink(pull_id=row.id, issue_id=issue.id)
            db.add(link)
        link.kind = refs[identifier]
        changed.add(issue.id)
    for link in old.values():
        db.delete(link)
    db.flush()
    for issue_id in sorted(changed):
        issue = db.get(models.Todos, issue_id)
        if issue is not None:
            workflow(db, issue)
    return sorted(issues)


def push_or_branch(db, repo, payload, event):
    if event == "create":
        branch = payload.get("ref") if payload.get("ref_type") == "branch" else None
    else:
        ref = payload.get("ref") or ""
        branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") and not payload.get("deleted") else None
    if not branch or branch == repo.default_branch:
        return
    preference = workspace_pref(db, repo.installation.workspace_id)
    branch_ids = identifiers(branch)
    commits = payload.get("commits") or []
    ids = branch_ids | set().union(*(identifiers(commit.get("message")) for commit in commits))
    issues = eligible_issues(db, repo, ids)
    for issue in sorted(issues.values(), key=lambda item: item.id):
        workflow(db, issue, branch=True)
    if not preference.link_commits:
        return
    for commit in commits:
        sha = commit.get("id", "")
        if not re.fullmatch(r"[a-fA-F0-9]{40,64}", sha):
            continue
        message = commit.get("message") or ""
        for identifier in branch_ids | identifiers(message):
            issue = issues.get(identifier)
            if not issue or db.query(models.GitHubCommit).filter_by(
                    issue_id=issue.id, repository=repo.name, sha=sha).first():
                continue
            db.add(models.GitHubCommit(
                issue_id=issue.id, repository=repo.name, sha=sha, message=message,
                subject=message.splitlines()[0] if message else sha[:12], branch=branch,
                url=f"https://github.com/{repo.name}/commit/{sha}",
                author_name=(commit.get("author") or {}).get("name")))
            db.flush()


def pull_numbers(db, repo, event, payload):
    if event.startswith("pull_request"):
        number = (payload.get("pull_request") or {}).get("number")
        return {number} if isinstance(number, int) else set()
    check = payload.get("check_run") or {}
    sha = check.get("head_sha") or payload.get("sha")
    refs = {item["number"] for item in check.get("pull_requests", [])
            if (item.get("base") or {}).get("repo", {}).get("id") == repo.github_id}
    if sha:
        refs.update(row.number for row in db.query(gh.PullRequest).filter_by(repository_id=repo.id, head_sha=sha))
    return refs


def public_link(slug, identifier):
    return client.PUBLIC_ISSUES + "/?" + urlencode({"workspace": slug, "issue": identifier})


async def backlink(token, repo_path, number, installation_id, slug, refs):
    marker = f"<!-- cadence-installation:{installation_id} -->"
    body = marker + "\nNo Cadence issues currently linked."
    if refs:
        body = marker + "\n**Cadence issues**\n" + "\n".join(
            f"- [{identifier}]({public_link(slug, identifier)})" for identifier in refs)
    path = f"{repo_path}/issues/{number}/comments"
    expected_login = f"{client.GITHUB_APP_SLUG}[bot]"
    async for comment in client.pages(path, token):
        author = comment.get("user") or {}
        if author.get("type") != "Bot" or author.get("login") != expected_login or not (comment.get("body") or "").startswith(marker):
            continue
        if comment["body"] != body:
            await client.request("PATCH", f"{repo_path}/issues/comments/{comment['id']}", token, data={"body": body})
        return
    if refs:
        await client.request("POST", path, token, data={"body": body})


def pull_json(pull, kind=None):
    return {"id": pull.id, "title": pull.title, "repository": pull.repository.name,
            "number": pull.number, "head_branch": pull.head_branch, "base_branch": pull.base_branch,
            "status": pull.state, "review": pull.review, "checks": pull.checks, "kind": kind,
            "changed_files": pull.changed_files, "additions": pull.additions, "deletions": pull.deletions,
            "url": f"https://github.com/{pull.repository.name}/pull/{pull.number}"}


async def handle_delivery(event, workspace_id, installation_id, payload):
    with SessionLocal() as db:
        installation = db.get(gh.Installation, installation_id)
        if not installation or installation.workspace_id != workspace_id or installation.status == "disconnected":
            return
        action = payload.get("action")
        if event == "installation" and action in {"deleted", "suspend"}:
            installation.status = "removed" if action == "deleted" else "suspended"
            if action == "deleted":
                db.query(gh.Repository).filter_by(installation_id=installation.id).update(
                    {"enabled": False, "authorized": False})
            db.commit()
            return
        if event in {"installation", "installation_repositories"}:
            await sync_installation(db, installation)
            db.commit()
            return
        if installation.status != "active":
            return
        repository_id = (payload.get("repository") or {}).get("id")
        repo = db.query(gh.Repository).filter_by(
            installation_id=installation_id, github_id=repository_id, authorized=True, enabled=True).first()
        if repo is None and installation.legacy_target:
            await sync_installation(db, installation)
            db.commit()
            repo = db.query(gh.Repository).filter_by(
                installation_id=installation_id, github_id=repository_id, authorized=True, enabled=True).first()
        if repo is None:
            return
        if event in {"push", "create"}:
            push_or_branch(db, repo, payload, event)
            db.commit()
            return
        numbers = pull_numbers(db, repo, event, payload)
        if not numbers:
            return
        path = client.github_repo_path(repo.name)
        token = await client.installation_token(installation_id, repo_id=repo.github_id, permissions={
            "metadata": "read", "pull_requests": "read", "statuses": "read", "checks": "read"})
        write_token = None
        for number in sorted(numbers):
            data, review, ci = await client.pull_snapshot(token, f"{path}/pulls/{number}")
            # Serialise updates per repository only while applying database changes.
            db.refresh(repo, with_for_update=True)
            db.refresh(installation)
            if not repo.authorized or not repo.enabled or installation.status != "active":
                return
            refs = save_pull(db, repo, data, review, ci)
            preference = workspace_pref(db, workspace_id)
            slug = db.get(models.Workspace, workspace_id).slug
            should_backlink = preference.backlinks and bool(client.PUBLIC_ISSUES)
            db.commit()
            if should_backlink and event == "pull_request":
                if write_token is None:
                    grant = "issues" if installation.permissions.get("issues") == "write" else "pull_requests"
                    if installation.permissions.get(grant) != "write":
                        raise RuntimeError("GitHub App needs comment write permission")
                    write_token = await client.installation_token(
                        installation_id, repo_id=repo.github_id, permissions={grant: "write"})
                await backlink(write_token, path, number, installation_id, slug, refs)
