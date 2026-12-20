"""Run locally with: python tests/test_github_workflow.py.

Uses the real FastAPI routes and queue with isolated SQLite and a fake GitHub.
Pass --serve BUILD_DIR to use the fixture for a browser smoke test.
"""
import asyncio
import copy
import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path
import sys
import unittest
import uuid
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

sys.path.insert(0, str(Path.cwd()))
os.environ["TODOAPP_DATABASE_URL"] = "sqlite://"
os.environ["CADENCE_BFF_ENABLED"] = "0"
os.environ["SECRET_KEY"] = secrets.token_urlsafe(48)
os.environ["GITHUB_WEBHOOK_SECRET"] = "integration-test-hook"
os.environ["GITHUB_ISSUE_BASE_URL"] = "https://cadence.test"
os.environ["GITHUB_CLIENT_SECRET"] = "integration-test-oauth"

import httpx
from cryptography.fernet import Fernet
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.pool import StaticPool

os.environ["GITHUB_TOKEN_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
import database
database.engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
database.SessionLocal.configure(bind=database.engine)


@event.listens_for(database.engine, "connect")
def database_options(connection, _):
    connection.execute("PRAGMA foreign_keys=ON")


import deps
import github_integration as github
import github_models as gh
import github_queue
from github_sync import references
import models
import provisioning
import redis_cache


async def dormant():
    await asyncio.Event().wait()


async def noop(*args):
    return None


redis_cache.ping = redis_cache.close = redis_cache.invalidate_issues = noop
github_queue.serve = dormant
from main import app
from migrate_github_workflow import migrate


class MockGitHub:
    def __init__(self):
        self.pulls = {}
        self.comments = []
        self.mutations = []
        self.writable = True
        self.fault = False

    async def info(self, install_id):
        account = {"id": 101, "login": "engineer", "type": "User"} if install_id == 11 else {
            "id": 102, "login": "example-org", "type": "Organization"}
        return {"account": account, "permissions": {"contents": "read", "pull_requests": "write"}}

    async def pages(self, path, token, field=None, **params):
        if path == "/installation/repositories":
            install = 11 if token == "installation-11" else 12
            yield {"id": install + 500, "full_name": "example/cadence" if install == 11 else "other/secret",
                   "default_branch": "main", "private": True}
        else:
            for row in self.comments:
                yield row

    async def token(self, installation_id, **scope):
        if scope.get("repo_id"):
            assert scope["repo_id"] == installation_id + 500
        return f"installation-{installation_id}"

    async def exchange(self, **params):
        return {"access_token": "personal-token", "refresh_token": "refresh-test", "expires_in": 3600}

    async def snapshot(self, token, path):
        if self.fault:
            self.fault = False
            raise httpx.ConnectError("test outage")
        return copy.deepcopy(self.pulls[int(path.rsplit("/", 1)[1])])

    async def request(self, method, path, token, **kwargs):
        if path == "/user":
            return {"id": 101, "login": "engineer"}
        if path == "/user/memberships/orgs/example-org":
            return {"state": "active", "role": "admin"}
        if method == "GET" and path == "/repos/example/cadence":
            return {"id": 511, "permissions": {"push": self.writable}}
        if method == "GET" and "/pulls/" in path:
            return self.pulls[int(path.rsplit("/", 1)[1])][0]
        data = kwargs["data"]
        self.mutations.append((method, path, token, data))
        if path.endswith("/comments"):
            self.comments.append({"id": 7, "body": data["body"], "user": {"type": "Bot", "login": "test-app[bot]"}})
        if "/issues/comments/" in path:
            self.comments[0]["body"] = data["body"]
        if path.endswith("/merge"):
            return {"merged": True}
        return {"id": 7}

    def pull(self, number, *, body="Fixes KEY-1", state="open", review="pending", target="main", checks="pending"):
        sha = ("%040x" % number)
        self.pulls[number] = ({"number": number, "title": f"Implement change {number}",
                               "body": body, "state": "closed" if state in {"merged", "closed"} else "open",
                               "merged": state == "merged", "draft": state == "draft",
                               "head": {"ref": f"feature-{number}", "sha": sha}, "base": {"ref": target},
                               "changed_files": 4, "additions": 19, "deletions": 2}, review, checks)


def setup():
    models.Base.metadata.drop_all(bind=database.engine)
    models.Base.metadata.create_all(bind=database.engine)
    with database.SessionLocal() as db:
        admin = models.Users(username="engineer", first_name="Casey")
        outsider = models.Users(username="other", first_name="Other")
        member = models.Users(username="member", first_name="Member")
        db.add_all([admin, outsider, member])
        db.flush()
        first = provisioning.create_workspace(db, admin, "Cadence Test", team_key="KEY")
        second = provisioning.create_workspace(db, outsider, "Other", team_key="KEY")
        db.add(models.WorkspaceMember(workspace_id=first.id, user_id=member.id, role="member"))
        db.add(models.TeamMember(team_id=first.teams[0].id, user_id=member.id))
        db.commit()
        users = {"admin": (admin.id, first.id), "other": (outsider.id, second.id), "member": (member.id, first.id)}

    async def context(x_fixture_user: str = ""):
        user_id, workspace_id = users.get(x_fixture_user, users["admin"])
        with database.SessionLocal() as db:
            membership = db.query(models.WorkspaceMember).filter_by(workspace_id=workspace_id, user_id=user_id).one()
            ctx = deps.Context(db, db.get(models.Users, user_id), db.get(models.Workspace, workspace_id), membership)
            if x_fixture_user == "key":
                ctx.auth_method = "api_key"
            yield ctx

    async def admin_guard(x_fixture_user: str = ""):
        async for ctx in context(x_fixture_user):
            if not ctx.is_admin:
                raise deps.Forbidden()
            yield ctx

    app.dependency_overrides[deps.require_workspace] = context
    app.dependency_overrides[deps.require_admin] = admin_guard
    return users


def send(client, event_name, payload, *, guid=None, valid=True):
    guid = guid or str(uuid.uuid4())
    body = json.dumps({"installation": {"id": 11}, "repository": {"id": 511}, **payload}).encode()
    signature = hmac.new(os.environ["GITHUB_WEBHOOK_SECRET"].encode(), body, hashlib.sha256).hexdigest()
    return guid, client.post("/github/webhook", content=body, headers={
        "X-Hub-Signature-256": "sha256=" + (signature if valid else "0" * 64),
        "X-GitHub-Event": event_name, "X-GitHub-Delivery": guid})


def mock_client(mock):
    return patch.multiple(github, request=mock.request, pages=mock.pages, oauth_token=mock.exchange,
                          installation_info=mock.info, installation_token=mock.token, pull_snapshot=mock.snapshot,
                          configured=lambda: True, CLIENT_ID="client-fixture", GITHUB_APP_SLUG="test-app")


def configure(client, installation_id):
    def state(response):
        assert 300 <= response.status_code < 400, response.text
        return parse_qs(urlsplit(response.headers["location"]).query)["state"][0]
    start = client.get("/api/github/install/start", follow_redirects=False)
    route = "/api/github/install/callback?" + urlencode({"state": state(start), "installation_id": installation_id})
    assign = client.get(route, follow_redirects=False)
    assert client.get(route, follow_redirects=False).status_code == 400
    done = client.get("/api/github/account/callback", params={"state": state(assign), "code": "fixture"}, follow_redirects=False)
    assert done.status_code == 307, done.text
    settings = client.get("/api/github/settings").json()
    repo = next(row for row in settings["installations"] if row["id"] == installation_id)["repositories"][0]
    assert client.put(f"/api/github/repositories/{repo['id']}", json={"enabled": True}).status_code == 204
    return repo


class GitHubWorkflowTest(unittest.TestCase):
    def test_link_parser_matches_cadence_team_keys(self):
        self.assertEqual(references("[KEY-1] Work", "feature/9-12-other", "Part of KEY-1 and A-3"),
                         {"KEY-1": "contributes", "9-12": "completes", "A-3": "contributes"})

    def test_legacy_migration_is_idempotent_and_leaves_collisions_unclaimed(self):
        users = setup()
        with database.SessionLocal() as db:
            db.add_all([
                models.Integration(workspace_id=users["admin"][1], provider="github",
                                   github_installation_id=11, target="example/cadence"),
                models.Integration(workspace_id=users["other"][1], provider="github",
                                   github_installation_id=11, target="other/secret"),
            ])
            db.commit()
        migrate()
        with database.SessionLocal() as db:
            self.assertIsNone(db.get(gh.Installation, 11))
            db.query(models.Integration).filter_by(workspace_id=users["other"][1]).delete()
            db.commit()
        migrate()
        migrate()
        with database.SessionLocal() as db:
            record = db.get(gh.Installation, 11)
            self.assertEqual(record.workspace_id, users["admin"][1])
            self.assertEqual(record.legacy_target, "example/cadence")

    def test_delivery_to_issue_and_permissions(self):
        users = setup()
        mock = MockGitHub()
        with mock_client(mock), TestClient(app) as client:
            def checked(response, code=200):
                self.assertEqual(code, response.status_code, response.text)
                return response.json() if response.content else None

            def fire(name, payload):
                guid, response = send(client, name, payload)
                checked(response, 202)
                self.assertTrue(asyncio.run(github_queue.process_next()))
                return guid

            configure(client, 11)
            configure(client, 12)
            checked(client.post("/api/teams/KEY/issues", json={"title": "Local changes"}), 201)
            checked(client.post("/api/teams/KEY/issues", json={"title": "Supporting work"}), 201)
            checked(client.post("/api/teams/KEY/issues?x_fixture_user=other", json={"title": "Private workspace"}), 201)
            path = "/api/issues/KEY-1"
            linked = "/api/github/issues/KEY-1"
            def status(expected):
                self.assertEqual(checked(client.get(path))["status"], expected)

            check = client.get("/api/github/account/start", follow_redirects=False)
            state = parse_qs(urlsplit(check.headers["location"]).query)["state"][0]
            checked(client.get("/api/github/account/callback", params={"state": state, "code": "fixture"}, follow_redirects=False), 307)
            with database.SessionLocal() as db:
                self.assertNotIn("personal-token", db.get(gh.Account, users["admin"][0]).credential)
            checked(client.put("/api/github/preferences", json={"branch_format": "feature/{issue_id}-{title}", "link_commits": True,
                                                                  "backlinks": True}), 204)
            _, bad = send(client, "create", {"ref": "key-1-update", "ref_type": "branch"}, valid=False)
            checked(bad, 403)
            fire("installation", {"action": "unsuspend"})
            fire("installation_repositories", {"action": "added"})
            guid = fire("create", {"ref": "key-1-update", "ref_type": "branch"})
            status("in_progress")
            self.assertTrue(checked(send(client, "create", {"ref": "key-1-update", "ref_type": "branch"}, guid=guid)[1], 202)["duplicate"])
            fire("push", {"ref": "refs/heads/key-1-update", "commits": [{"id": "f" * 40, "message": "KEY-1 modify"}]})
            self.assertEqual(len(checked(client.get(linked))["commits"]), 1)
            self.assertEqual(checked(client.get(path + "?x_fixture_user=other"))["status"], "cadence")
            mock.pull(1, state="draft", body="Fixes KEY-1\nPart of KEY-2")
            fire("pull_request", {"pull_request": {"number": 1}})
            status("in_progress")
            self.assertEqual(checked(client.get("/api/github/issues/KEY-2"))["pulls"][0]["kind"], "contributes")
            mock.pull(1, body="Fixes KEY-1\nPart of KEY-2")
            fire("pull_request", {"pull_request": {"number": 1}})
            status("in_review")
            mock.pull(1, review="approved", body="Fixes KEY-1\nPart of KEY-2")
            fire("pull_request_review", {"pull_request": {"number": 1}})
            fire("pull_request_review_comment", {"pull_request": {"number": 1}})
            status("ready_to_merge")
            self.assertEqual(len(mock.comments), 1)
            self.assertIn("issue=KEY-2", mock.comments[0]["body"])
            pull = checked(client.get(linked))["pulls"][0]
            action = linked + f"/pulls/{pull['id']}"
            checked(client.post(action + "/review?x_fixture_user=key", json={"event": "APPROVE"}), 403)
            checked(client.post(action + "/review?x_fixture_user=other", json={"event": "APPROVE"}), 404)
            mock.writable = False
            checked(client.put(action + "/merge", json={"method": "squash"}), 403)
            mock.writable = True
            checked(client.post(action + "/review", json={"event": "APPROVE"}), 204)
            checked(client.put(action + "/merge", json={"method": "squash"}), 204)
            self.assertEqual(mock.mutations[-1][2], "personal-token")
            mock.pull(2, state="closed")
            fire("pull_request", {"pull_request": {"number": 2}})
            mock.pull(3, state="closed", target="release")
            fire("pull_request", {"pull_request": {"number": 3}})
            mock.pull(1, state="merged", body="Fixes KEY-1\nPart of KEY-2")
            fire("pull_request", {"pull_request": {"number": 1}})
            status("ready_to_merge")
            mock.pull(2, state="merged")
            mock.fault = True
            guid = fire("pull_request", {"pull_request": {"number": 2}})
            with database.SessionLocal() as db:
                row = db.get(gh.Delivery, guid)
                self.assertEqual(row.state, "queued")
                row.available_at = models.utcnow() - timedelta(seconds=2)
                db.commit()
            self.assertTrue(asyncio.run(github_queue.process_next()))
            status("done")
            mock.pull(2, state="merged", checks="passing")
            sha = mock.pulls[2][0]["head"]["sha"]
            fire("check_run", {"check_run": {"head_sha": sha, "pull_requests": []}})
            fire("status", {"sha": sha})
            pulls = checked(client.get(linked))["pulls"]
            self.assertEqual(next(item["checks"] for item in pulls if item["number"] == 2), "passing")
            self.assertEqual(checked(client.get(linked + "?x_fixture_user=other"))["pulls"], [])
            settings = checked(client.get("/api/github/settings"))
            checked(client.put(f"/api/github/teams/{settings['teams'][0]['id']}/workflow?x_fixture_user=member",
                               json={"statuses": gh.WORKFLOW, "branches": ["release/*"]}), 403)
            checked(client.put(f"/api/github/teams/{settings['teams'][0]['id']}/workflow",
                               json={"statuses": gh.WORKFLOW, "branches": ["release/*"]}), 204)
            checked(client.delete("/api/github/installations/11?x_fixture_user=other"), 404)
            checked(client.delete("/api/github/installations/11"), 204)
            self.assertEqual(checked(client.get(linked))["pulls"], [])
            self.assertEqual(checked(client.get(linked))["commits"], [])


def serve_fixture(directory):
    setup()
    mock = MockGitHub()
    with mock_client(mock), TestClient(app) as client:
        configure(client, 11)
        cycle = client.get("/api/teams/KEY/cycles/current").json()["cycle"]
        data = client.post("/api/teams/KEY/issues", json={"title": "Fixture work item", "cycle_id": cycle["id"]})
        assert data.status_code == 201, data.text
        for number in range(1, 5):
            mock.pull(number, body="Part of KEY-1")
            assert send(client, "pull_request", {"pull_request": {"number": number}})[1].status_code == 202
            assert asyncio.run(github_queue.process_next())
        app.mount("/", StaticFiles(directory=directory, html=True), name="fixture-ui")
        import uvicorn
        uvicorn.run(app, host="127.0.0.1", port=17823)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--serve":
        serve_fixture(sys.argv[2])
    else:
        unittest.main()
