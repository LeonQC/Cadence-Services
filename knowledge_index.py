"""Build project embeddings from authorized storage in a separate operator process."""
import argparse
import json
import logging
import time

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

import models
from database import SessionLocal, engine
from knowledge_search import EmbeddingUnavailable, Encoder, revision, sources, vector_table_exists

log = logging.getLogger(__name__)
CHUNK_SIZE = 850
OVERLAP = 110
BATCH_SIZE = 16

VECTOR_TABLE_DDL = """
    CREATE TABLE IF NOT EXISTS cadence_knowledge_vectors (
        project_id integer NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        model varchar(200) NOT NULL,
        kind varchar(12) NOT NULL,
        source_id varchar(36) NOT NULL,
        page integer NOT NULL,
        revision char(64) NOT NULL,
        chunk integer NOT NULL,
        body text NOT NULL,
        embedding vector NOT NULL,
        PRIMARY KEY (project_id, model, kind, source_id, page, revision, chunk)
    )
"""

INSERT_VECTOR = """
    INSERT INTO cadence_knowledge_vectors
        (project_id, model, kind, source_id, page, revision, chunk, body, embedding)
    VALUES (:project_id, :model, :kind, :source_id, :page, :revision, :chunk, :body,
            CAST(:embedding AS vector))
    ON CONFLICT DO NOTHING
"""


def init_schema():
    if engine.dialect.name != "postgresql":
        raise RuntimeError("A PostgreSQL database is required to initialize vectors.")
    with engine.begin() as connection:
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        connection.execute(text(VECTOR_TABLE_DDL))


def passages(body):
    value = " ".join(body.split())
    offset = 0
    while offset < len(value):
        end = offset + CHUNK_SIZE
        yield value[offset:end]
        if end >= len(value):
            break
        offset = end - OVERLAP


def index_project(project_id, encoder, *, document_id=None):
    with SessionLocal() as db:
        if not vector_table_exists(db):
            raise RuntimeError("Run python -m knowledge_index --init on PostgreSQL first.")
        if not db.get(models.Project, project_id):
            raise RuntimeError("Project not found.")
        source = sources(db, project_id)
        query = db.query(*source.c, revision(source).label("revision"))
        if document_id is not None:
            query = query.filter(source.c.kind == "document", source.c.source_id == document_id)
        current = query.all()
        seen = set(db.execute(text("""
            SELECT DISTINCT kind, source_id, page, revision FROM cadence_knowledge_vectors
            WHERE project_id = :project_id AND model = :model
              AND (:scope = '' OR (kind = 'document' AND source_id = :scope))
        """), {"project_id": project_id, "model": encoder.model, "scope": document_id or ""}))
    indexed = 0
    for row in current:
        if (row.kind, row.source_id, row.page, row.revision) in seen:
            continue
        chunks = list(passages(row.body))
        if not chunks:
            continue
        records = []
        for offset in range(0, len(chunks), BATCH_SIZE):
            batch = chunks[offset:offset + BATCH_SIZE]
            context = f"{row.identifier or ''} {row.title}".strip()
            embeddings = encoder.embed([f"{context}\n{chunk}" for chunk in batch])
            for number, (body, vector) in enumerate(zip(batch, embeddings), start=offset):
                records.append({"project_id": project_id, "model": encoder.model, "kind": row.kind,
                                "source_id": row.source_id, "page": row.page, "revision": row.revision,
                                "chunk": number, "body": body, "embedding": json.dumps(vector)})
        # Store an entire source revision together. A partial embedding attempt
        # must not mark a source revision as complete.
        with SessionLocal() as db:
            db.execute(text(INSERT_VECTOR), records)
            db.commit()
        indexed += 1
    return indexed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--init", action="store_true", help="Install pgvector and create the vector table.")
    parser.add_argument("--project", type=int, help="Project ID to index.")
    parser.add_argument("--watch", type=int, metavar="SECONDS", help="Repeat in this dedicated worker.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not args.init and not args.project:
        parser.error("use --init or provide --project")
    if args.watch is not None and (args.watch < 5 or not args.project):
        parser.error("--watch requires --project and an interval of at least 5 seconds")
    if args.init:
        init_schema()
        log.info("Knowledge vector schema is ready.")
    if not args.project:
        return
    encoder = Encoder.configured()
    if encoder is None:
        parser.error("configure CADENCE_TEI_URL and CADENCE_TEI_MODEL")
    while True:
        try:
            indexed = index_project(args.project, encoder)
            if indexed or args.watch is None:
                log.info("Indexed %s source revisions for project %s.", indexed, args.project)
        except (EmbeddingUnavailable, SQLAlchemyError) as exc:
            if args.watch is None:
                log.error("Indexing failed (%s). Check database and TEI configuration.", type(exc).__name__)
                raise SystemExit(1) from None
            log.warning("Indexing will retry (%s).", type(exc).__name__)
        if args.watch is None:
            return
        time.sleep(args.watch)


if __name__ == "__main__":
    main()
