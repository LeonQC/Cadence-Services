"""Run from Cadence-Services with python -B tests/smoke_local_rag.py.

Uses loopback PostgreSQL + pgvector, TEI and LiteLLM. Pass --kafka for a temporary topic
on a local broker. The default event transport is in memory. All fixtures and tables live in one rolled back transaction.
"""
import argparse
import io
import os
from pathlib import Path
import secrets
import sys
from uuid import uuid4
from unittest.mock import patch

sys.path.insert(0, str(Path.cwd()))
os.environ["CADENCE_BFF_ENABLED"] = "0"
os.environ["SECRET_KEY"] = secrets.token_urlsafe(48)

from fastapi import FastAPI
from fastapi.testclient import TestClient
from reportlab.pdfgen import canvas
from sqlalchemy.orm import sessionmaker
from sqlalchemy import text

import database
import deps
import document_worker
import document_storage
from document_models import DocumentFile, DocumentObject, VectorJob, ProjectDocument
import vector_worker
import knowledge_answer
import knowledge_index
import knowledge_search
import models
import provisioning
from routers import auth, documents, knowledge


def exercise(sessions, encoder, kafka):
    app = FastAPI()
    app.include_router(documents.router)
    app.include_router(knowledge.router)
    with sessions() as db:
        owner = models.Users(username="smoke")
        db.add(owner)
        db.flush()
        workspace = provisioning.create_workspace(db, owner, "Smoke test", team_key="RAG")
        project = models.Project(name="Smoke", team_id=workspace.teams[0].id)
        db.add(project)
        db.commit()
        token = auth.create_access_token(owner.username, owner.id)
        base = f"/api/projects/{project.id}"
        project_id = project.id

    output = io.BytesIO()
    pdf = canvas.Canvas(output)
    fact = "For duplicate payments the service must return HTTP 409."
    pdf.drawString(72, 720, fact)
    pdf.save()
    with TestClient(app) as client:
        client.cookies.set("access_token", token)
        upload = client.post(base + "/documents?filename=payments.pdf", content=output.getvalue())
        assert upload.status_code == 202, upload.status_code
        with sessions() as db:
            doc_id = upload.json()["id"]
            if os.getenv("CADENCE_S3_BUCKET"):
                assert db.get(DocumentFile, doc_id) is None
                assert db.get(DocumentObject, doc_id)
        if kafka:
            from kafka_fixture import kafka_deliver_twice
            kafka_deliver_twice()
        else:
            jobs = []
            assert document_worker.publish_pending(lambda key, message: jobs.append(message)) == 1
            assert document_worker.index_document(jobs[0])
            assert not document_worker.index_document(jobs[0])
        with patch.object(knowledge_index, "index_project", side_effect=knowledge_search.EmbeddingUnavailable):
            assert vector_worker.process_one(encoder)
        assert not vector_worker.process_one(encoder)
        with sessions() as db:
            job = db.query(VectorJob).one()
            assert job.attempts == 1
            job.available_at = models.utcnow()
            db.commit()
        assert vector_worker.process_one(encoder)
        assert not vector_worker.process_one(encoder)
        download = client.get(base + "/documents/" + upload.json()["id"] + "/file")
        assert download.content == output.getvalue()
        if os.getenv("CADENCE_S3_BUCKET"):
            with sessions() as db:
                doc = db.get(ProjectDocument, doc_id)
                document_storage.client().delete_object(**document_storage.location(doc))
            assert client.get(base + "/documents/" + doc_id + "/file").status_code == 503
        assert knowledge_index.index_project(project_id, encoder) == 0
        if os.getenv("CADENCE_RERANK_URL"):
            with sessions() as db:
                db.add(models.Todos(project_id=project_id, number=1,
                                    team_id=db.get(models.Project, project_id).team_id,
                                    title="Duplicate payments", description="Schedule a review of the HTTP code next month."))
                db.commit()
            assert knowledge_index.index_project(project_id, encoder) == 1
            check = client.post(base + "/knowledge-search", json={
                "query": "What is the required HTTP code for duplicate payments?",
            }).json()
            assert check["ranking"] == "cross_encoder"
            assert check["hits"][0]["source_id"] == doc_id
        result = client.post(base + "/knowledge-answer", json={
            "query": "What is the required HTTP code for duplicate payments?",
        })
        assert result.status_code == 200, result.status_code
        answer = result.json()
        assert answer["retrieval_mode"] == "hybrid" and answer["status"] == "answered"
        assert answer["sources"][0]["page"] == 1
        assert answer["sources"][0]["source_id"] == upload.json()["id"]
        statement = answer["statements"][0]
        assert "409" in statement["text"] and statement["citations"][0]["quote"] in fact


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kafka", action="store_true")
    parser.add_argument("--s3", action="store_true")
    args = parser.parse_args()
    if args.s3 and os.getenv("CADENCE_S3_ENDPOINT") != "http://127.0.0.1:9000":
        parser.error("S3 smoke tests require the local RustFS endpoint")
    os.environ["CADENCE_S3_BUCKET"] = "cadence-smoke" if args.s3 else ""
    if args.kafka and document_worker.BROKER not in ("localhost:9092", "127.0.0.1:9092"):
        raise SystemExit("Use a local test broker on port 9092.")
    engine = database.engine
    encoder = knowledge_search.Encoder.configured()
    if (engine.dialect.name != "postgresql" or engine.url.host not in {"127.0.0.1", "localhost"}
            or not encoder or encoder.url != "http://127.0.0.1:8081"
            or knowledge_answer.Gateway.configured().base_url != "http://127.0.0.1:4000/v1"):
        raise SystemExit("Use the local stack from KNOWLEDGE_ANSWERS.md.")
    schema = "smoke_" + uuid4().hex
    with engine.connect() as conn:
        tx = conn.begin()
        try:
            conn.execute(text(f"CREATE SCHEMA {schema}"))
            conn.execute(text(f"SET LOCAL search_path TO {schema}"))
            database.Base.metadata.create_all(conn, checkfirst=False)
            # The extension type and operators live in public. Shadow all business
            # tables with the new schema before enabling pgvector resolution.
            conn.execute(text(f"SET LOCAL search_path TO {schema}, public"))
            conn.execute(text(knowledge_index.VECTOR_TABLE_DDL.replace(" IF NOT EXISTS", "")))
            sessions = sessionmaker(bind=conn, join_transaction_mode="create_savepoint")
            with (patch.object(deps, "SessionLocal", sessions),
                  patch.object(document_worker, "SessionLocal", sessions),
                  patch.object(vector_worker, "SessionLocal", sessions),
                  patch.object(knowledge_index, "SessionLocal", sessions)):
                exercise(sessions, encoder, args.kafka)
        finally:
            tx.rollback()
    print("Verified PDF upload, indexing, hybrid retrieval, gateway answer and page citation. Rolled back.")


if __name__ == "__main__":
    main()
