"""Drain durable document embedding jobs independently of the PDF parser."""
import argparse
from datetime import timedelta
import logging
import time

from sqlalchemy.exc import SQLAlchemyError

import knowledge_index
from database import SessionLocal
from document_models import ProjectDocument, VectorJob
from knowledge_search import Encoder, EmbeddingUnavailable
from models import utcnow


def process_one(encoder):
    with SessionLocal() as db:
        job = (db.query(VectorJob).filter(VectorJob.available_at <= utcnow())
               .order_by(VectorJob.available_at, VectorJob.document_id)
               .with_for_update(skip_locked=True).first())
        if not job:
            return False
        doc = db.get(ProjectDocument, job.document_id)
        if not doc or doc.status != "ready":
            db.delete(job)
        else:
            try:
                # Vector revisions are idempotent even if we crash before acknowledging.
                knowledge_index.index_project(doc.project_id, encoder, document_id=doc.id)
            except (EmbeddingUnavailable, SQLAlchemyError, RuntimeError) as exc:
                job.attempts += 1
                job.available_at = utcnow() + timedelta(seconds=min(300, 2 ** min(job.attempts, 9)))
                logging.warning("Embedding deferred (%s), attempt %d", type(exc).__name__, job.attempts)
            else:
                db.delete(job)
        db.commit()
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Drain currently available jobs and exit")
    args = parser.parse_args()
    encoder = Encoder.configured()
    if not encoder:
        parser.error("Configure CADENCE_TEI_URL and CADENCE_TEI_MODEL")
    while True:
        try:
            if process_one(encoder):
                continue
            if args.once:
                return
        except SQLAlchemyError:
            if args.once:
                raise
            logging.warning("Vector queue unavailable, retrying")
        time.sleep(2)


if __name__ == "__main__":
    main()
