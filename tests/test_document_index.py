"""Integration checks for document uploads, Kafka indexing, and access rules.

Run from Cadence-Services. By default Kafka delivery is simulated.
Pass --kafka to use a disposable topic on the configured Docker broker.
"""
import argparse
import io
import json
import os
import secrets
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))
os.environ["CADENCE_S3_BUCKET"] = ""
os.environ["TODOAPP_DATABASE_URL"] = "sqlite://"
os.environ["CADENCE_BFF_ENABLED"] = "0"
os.environ["SECRET_KEY"] = secrets.token_urlsafe(48)

from fastapi.testclient import TestClient
from reportlab.pdfgen import canvas
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

import database

database.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
database.SessionLocal.configure(bind=database.engine)

import deps
import github_queue
import models
import provisioning
import redis_cache
import document_worker as worker
from kafka_fixture import kafka_deliver_twice
from document_models import DocumentEvent, DocumentPage, ProjectDocument
from main import app


async def offline(*args):
    return None


redis_cache.ping = redis_cache.close = offline
github_queue.serve = offline


def setup_fixture():
    models.Base.metadata.drop_all(database.engine)
    models.Base.metadata.create_all(database.engine)
    with database.SessionLocal() as db:
        owner = models.Users(username="owner", first_name="Document")
        other = models.Users(username="outside", first_name="Other")
        db.add_all([owner, other])
        db.flush()
        main = provisioning.create_workspace(db, owner, "Document demo", team_key="DOC")
        outside = provisioning.create_workspace(db, other, "Other workspace", team_key="DOC")
        team = main.teams[0]
        doc_project = models.Project(name="API release", team_id=team.id)
        second_project = models.Project(name="Separate project", team_id=team.id)
        db.add_all([doc_project, second_project])
        db.commit()
        accounts = {"owner": (owner.id, main.id), "outside": (other.id, outside.id)}
        projects = (doc_project.id, second_project.id)

    async def context(actor: str = "owner"):
        user_id, workspace_id = accounts[actor]
        with database.SessionLocal() as db:
            membership = db.query(models.WorkspaceMember).filter_by(workspace_id=workspace_id, user_id=user_id).one()
            yield deps.Context(db, db.get(models.Users, user_id), db.get(models.Workspace, workspace_id), membership)

    app.dependency_overrides[deps.require_workspace] = context
    return projects


def sample_pdf():
    output = io.BytesIO()
    doc = canvas.Canvas(output)
    doc.drawString(72, 720, "API release requirements")
    doc.showPage()
    doc.drawString(72, 720, "Acceptance criteria: reject duplicate requests.")
    doc.save()
    return output.getvalue()


REAL_KAFKA = False


class DocumentTest(unittest.TestCase):
    def test_upload_index_search_and_scope(self):
        project, separate = setup_fixture()
        base = f"/api/projects/{project}"
        pdf = sample_pdf()
        with TestClient(app) as client:
            self.assertEqual(client.post(base + "/documents?filename=fake.pdf", content=b"not PDF").status_code, 415)
            response = client.post(base + "/documents?filename=requirements.pdf",
                                   content=pdf, headers={"Content-Type": "application/pdf"})
            self.assertEqual(response.status_code, 202, response.text)
            data = response.json()
            self.assertEqual(data["status"], "queued")
            self.assertEqual(client.get(base + "/document-search", params={"q": "Acceptance criteria"}).json(), {"hits": []})
            if REAL_KAFKA:
                kafka_deliver_twice()
            else:
                sent = []
                self.assertEqual(worker.publish_pending(lambda key, msg: sent.append(msg)), 1)
                self.assertEqual(worker.publish_pending(lambda key, msg: sent.append(msg)), 0)
                self.assertFalse(worker.index_document({**sent[0], "workspace_id": 900}))
                self.assertTrue(worker.index_document(sent[0]))
                self.assertFalse(worker.index_document(sent[0]))
            with database.SessionLocal() as db:
                self.assertEqual(db.query(DocumentPage).count(), 2)
                self.assertEqual(db.get(ProjectDocument, data["id"]).status, "ready")
                self.assertIsNotNone(db.query(DocumentEvent).one().published_at)
            result = client.get(base + "/document-search", params={"q": "Acceptance criteria"}).json()["hits"]
            self.assertEqual([(hit["page"], hit["name"]) for hit in result], [(2, "requirements.pdf")])
            path = f"/documents/{data['id']}/file"
            self.assertEqual(client.get(base + path).content, pdf)
            self.assertEqual(client.get(f"/api/projects/{separate}" + path).status_code, 404)
            for route in ("/documents", path, "/document-search?q=criteria"):
                response = client.get(base + route, params={"actor": "outside", "q": "criteria"})
                self.assertEqual(response.status_code, 404, response.text)
            with TestClient(app) as retry:
                broken = retry.post(base + "/documents?filename=broken.pdf", content=b"%PDF-1.4\ninvalid")
                self.assertEqual(broken.status_code, 202)
                sent = []
                worker.publish_pending(lambda key, msg: sent.append(msg))
                self.assertTrue(worker.index_document(sent[0]))
                self.assertEqual(retry.get(base + "/documents").json()["documents"][0]["status"], "failed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--kafka", action="store_true")
    REAL_KAFKA = parser.parse_args().kafka
    unittest.main(argv=[sys.argv[0]])
