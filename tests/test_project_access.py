"""Run from Cadence-Services: python -B tests/test_project_access.py."""
import os
import secrets
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path.cwd()))
os.environ["TODOAPP_DATABASE_URL"] = "sqlite://"
os.environ["CADENCE_BFF_ENABLED"] = "0"
os.environ["SECRET_KEY"] = secrets.token_urlsafe(48)

from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

import database

database.engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
database.SessionLocal.configure(bind=database.engine)

import deps
import github_queue
import models
import provisioning
import redis_cache
from document_models import DocumentPage, ProjectDocument
from project_audit import ProjectAuditEvent
from main import app


async def offline(*args):
    return None


redis_cache.ping = redis_cache.close = github_queue.serve = offline


class ProjectAccessTest(unittest.TestCase):
    def setUp(self):
        models.Base.metadata.drop_all(database.engine)
        models.Base.metadata.create_all(database.engine)
        with database.SessionLocal() as db:
            owner = models.Users(username="owner")
            member = models.Users(username="member")
            other_team_user = models.Users(username="other_team")
            outside = models.Users(username="outside")
            db.add_all([owner, member, other_team_user, outside])
            db.flush()
            workspace = provisioning.create_workspace(db, owner, "First workspace", team_key="FIRST")
            elsewhere = provisioning.create_workspace(db, outside, "Other workspace", team_key="OTHER")
            team = workspace.teams[0]
            separate = provisioning.create_team(db, workspace, "Private team", key="SEPARATE",
                                                members=[other_team_user])
            for account in (member, other_team_user):
                db.add(models.WorkspaceMember(workspace_id=workspace.id, user_id=account.id, role="member"))
            db.add(models.TeamMember(team_id=team.id, user_id=member.id))
            project = models.Project(team_id=team.id, name="Existing project", status="planned")
            db.add(project)
            db.flush()
            # A pre-existing inconsistent association must not expose a different team's issue.
            db.add(models.Todos(team_id=separate.id, project_id=project.id, number=1, title="Restricted ticket"))
            db.commit()
            self.actors = {
                "owner": (owner.id, workspace.id),
                "member": (member.id, workspace.id),
                "other_team": (other_team_user.id, workspace.id),
                "outside": (outside.id, elsewhere.id),
            }
            self.project_id = project.id

        async def context(request: Request):
            actor = request.headers.get("x-test-actor", "owner")
            user_id, workspace_id = self.actors[actor]
            with database.SessionLocal() as db:
                membership = db.query(models.WorkspaceMember).filter_by(workspace_id=workspace_id, user_id=user_id).one()
                yield deps.Context(db, db.get(models.Users, user_id), db.get(models.Workspace, workspace_id), membership)

        app.dependency_overrides[deps.require_workspace] = context
        self.addCleanup(app.dependency_overrides.clear)
        self.url = f"/api/projects/{self.project_id}"

    def test_issue_reactions_and_file_only_activity(self):
        with database.SessionLocal() as db:
            team = db.query(models.Team).filter_by(key="FIRST").one()
            db.add(models.Todos(team_id=team.id, number=7, title="Test issue"))
            db.commit()
        path = "/api/issues/FIRST-7"
        url = path + "/reactions"
        with TestClient(app) as client, patch.dict(os.environ, CADENCE_S3_BUCKET=""):
            emoji = client.get(url).json()["options"][0]
            add = url + "/" + emoji + "?active=true"
            for actor in ("other_team", "outside"):
                headers = {"x-test-actor": actor}
                self.assertEqual(client.get(url, headers=headers).status_code, 404)
                self.assertEqual(client.put(add, headers=headers).status_code, 404)
            self.assertEqual(client.put(url+"/invalid?active=true").status_code, 422)
            for _ in range(2):
                self.assertEqual(client.put(add).json()["reactions"][0]["count"], 1)
            member = {"x-test-actor": "member"}
            self.assertFalse(client.get(url, headers=member).json()["reactions"][0]["mine"])
            self.assertEqual(client.put(add, headers=member).json()["reactions"][0]["count"], 2)
            client.put(url + "/" + emoji + "?active=false")
            self.assertEqual(client.get(url).json()["reactions"],
                             [{"emoji": emoji, "count": 1, "mine": False}])
            files = path + "/comments/files"
            saved = client.post(files, files={"files": ("spec.txt", b"sample")})
            self.assertEqual(saved.status_code, 201)
            link = files + "/" + saved.json()["files"][0]["id"]
            self.assertEqual(client.get(link).content, b"sample")
            self.assertEqual(client.get(link, headers={"x-test-actor":"outside"}).status_code, 404)

    def test_project_reads_and_writes_follow_team_membership(self):
        with TestClient(app) as client:
            for actor in ("other_team", "outside"):
                headers = {"x-test-actor": actor}
                self.assertEqual(client.get(self.url, headers=headers).status_code, 404)
                self.assertEqual(client.patch(self.url, headers=headers, json={"name": "Hidden"}).status_code, 404)
            self.assertEqual(client.get(self.url).json()["name"], "Existing project")
            self.assertEqual(client.get(self.url).json()["issues"], [])
            counts = client.get("/api/teams/FIRST/projects").json()["projects"][0]
            self.assertEqual(counts["total_issues"], 0)
            response = client.patch(self.url, headers={"x-test-actor": "member"},
                                    json={"name": "Renamed", "lead_id": self.actors["member"][0]})
            self.assertEqual(response.status_code, 200, response.text)
            wrong_lead = client.patch(self.url, json={"name": "Invalid", "lead_id": self.actors["other_team"][0]})
            self.assertEqual(wrong_lead.status_code, 422, wrong_lead.text)
            self.assertEqual(client.get(self.url).json()["name"], "Renamed")
            created = client.post("/api/teams/FIRST/projects", json={"name": "New project"})
            self.assertEqual(created.status_code, 201, created.text)
        with database.SessionLocal() as db:
            updates = db.query(ProjectAuditEvent).filter_by(action="project.update").all()
            self.assertEqual([(item.actor_id, item.project_id) for item in updates],
                             [(self.actors["member"][0], self.project_id)])

    def test_document_scope_and_workspace_audit(self):
        file_data = b"%PDF-1.4\nASCII fixture body"
        with TestClient(app) as client:
            wrong_team = {"x-test-actor": "other_team"}
            endpoint = self.url + "/documents"
            self.assertEqual(client.get(endpoint, headers=wrong_team).status_code, 404)
            self.assertEqual(client.post(endpoint + "?filename=report.pdf", headers=wrong_team, content=file_data).status_code, 404)
            self.assertEqual(client.get(self.url + "/document-search?q=criteria", headers=wrong_team).status_code, 404)
            uploaded = client.post(endpoint + "?filename=report.pdf", content=file_data)
            self.assertEqual(uploaded.status_code, 202, uploaded.text)
            document_id = uploaded.json()["id"]
            with database.SessionLocal() as db:
                db.get(ProjectDocument, document_id).status = "ready"
                db.add(DocumentPage(document_id=document_id, number=3, text="Private acceptance criteria"))
                db.commit()
            path = endpoint + f"/{document_id}/file"
            self.assertEqual(client.get(path, headers=wrong_team).status_code, 404)
            self.assertEqual(client.get(path).content, file_data)
            result = client.get(self.url + "/document-search?q=criteria").json()
            self.assertEqual(result["hits"][0]["page"], 3)
            audit = "/api/settings/audit"
            self.assertEqual(client.get(audit, headers={"x-test-actor": "member"}).status_code, 403)
            self.assertEqual(client.get(audit, headers={"x-test-actor": "outside"}).json()["events"], [])
            response = client.get(audit + "?limit=2")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "private, no-store")
            first = response.json()
            self.assertEqual([row["action"] for row in first["events"]], ["document.search", "document.open"])
            self.assertNotIn("criteria", response.text)
            self.assertNotIn("report.pdf", response.text)
            second = client.get(audit, params={"before_id": first["next_before_id"]}).json()
            self.assertEqual([row["action"] for row in second["events"]], ["document.upload"])
            self.assertIsNone(second["next_before_id"])

    def test_knowledge_search_combines_issues_and_pages_without_leaking(self):
        with database.SessionLocal() as db:
            project = db.get(models.Project, self.project_id)
            issue = models.Todos(team_id=project.team_id, project_id=project.id, number=2,
                                title="Acceptance criteria", description="Allow duplicate request retries safely.")
            foreign_issue = db.query(models.Todos).filter_by(title="Restricted ticket").one()
            foreign_issue.description = "Acceptance criteria for a different team."
            doc = ProjectDocument(id=str(uuid4()), project_id=project.id,
                                  name="API requirements.pdf", status="ready", size=100)
            db.add_all([issue, doc])
            db.flush()
            db.add_all([
                DocumentPage(document_id=doc.id, number=1, text="General introduction."),
                DocumentPage(document_id=doc.id, number=2, text="Acceptance criteria: reject duplicate payments."),
            ])
            db.commit()

        path = self.url + "/knowledge-search"
        with patch.dict(os.environ, {"CADENCE_TEI_URL": "", "CADENCE_TEI_MODEL": ""}), TestClient(app) as client:
            answer = client.post(path, json={"query": "Acceptance criteria"})
            self.assertEqual(answer.status_code, 200, answer.text)
            result = answer.json()
            self.assertEqual(result["mode"], "keyword")
            self.assertEqual(result["semantic_status"], "not_configured")
            self.assertEqual({(hit["kind"], hit["page"]) for hit in result["hits"]},
                             {("issue", None), ("document", 2)})
            self.assertNotIn("Restricted ticket", answer.text)
            self.assertEqual(client.post(path, json={"query": "FIRST-2"}).json()["hits"][0]["identifier"], "FIRST-2")
            for actor in ("other_team", "outside"):
                restricted = client.post(path, json={"query": "Acceptance criteria"}, headers={"x-test-actor": actor})
                self.assertEqual(restricted.status_code, 404)
            audit = client.get("/api/settings/audit").json()
            self.assertEqual(audit["events"][0]["action"], "knowledge.search")
            self.assertNotIn("Acceptance criteria", str(audit))

    def test_mutation_rolls_back_if_audit_fails(self):
        with TestClient(app, raise_server_exceptions=False) as client:
            with patch("project_audit.record", side_effect=RuntimeError("Fixture audit failure")):
                response = client.patch(self.url, json={"name": "Uncommitted name"})
                self.assertEqual(response.status_code, 500)
            self.assertEqual(client.get(self.url).json()["name"], "Existing project")
            with database.SessionLocal() as db:
                self.assertEqual(db.query(ProjectAuditEvent).filter_by(action="project.update").count(), 0)


if __name__ == "__main__":
    unittest.main()
