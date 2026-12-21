"""Private S3 objects with legacy database fallback and content verification."""
import base64
import hashlib
import os
from cadence_metrics import storage_time
from contextlib import closing
from functools import lru_cache

from database import SessionLocal, engine
from document_formats import TYPES, suffix
from document_models import DocumentFile, DocumentObject, ProjectDocument, VectorJob


class StorageError(RuntimeError):
    pass


@lru_cache
def client():
    import boto3
    from botocore.config import Config
    endpoint = os.getenv("CADENCE_S3_ENDPOINT") or None
    options = {}
    if endpoint:
        from urllib.parse import urlsplit
        url = urlsplit(endpoint)
        internal = os.getenv("CADENCE_CONTAINER") == "1" and endpoint == "http://storage:9000"
        if not internal and url.scheme != "https" and not (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1"}):
            raise StorageError("Use HTTPS for remote storage")
        options = dict(aws_access_key_id=os.environ["CADENCE_S3_ACCESS_KEY"],
                       aws_secret_access_key=os.environ["CADENCE_S3_SECRET_KEY"])
    return boto3.client("s3", endpoint_url=endpoint, region_name=os.getenv("CADENCE_S3_REGION", "us-east-1"),
                        config=Config(connect_timeout=3, read_timeout=12, retries={"max_attempts": 2}), **options)


def location(doc):
    return {"Bucket": os.environ["CADENCE_S3_BUCKET"],
            "Key": f"projects/{doc.project_id}/documents/{doc.id}.{suffix(doc.name)}"}


def store(doc, content):
    if not os.getenv("CADENCE_S3_BUCKET"):
        return DocumentFile(document_id=doc.id, content=content)
    digest = hashlib.sha256(content).hexdigest()
    try:
        with storage_time("document", "put"):
            client().put_object(**location(doc), Body=content, ContentType=TYPES[suffix(doc.name)],
                                ChecksumSHA256=base64.b64encode(bytes.fromhex(digest)).decode())
    except Exception:
        raise StorageError("Document upload failed") from None
    return DocumentObject(document_id=doc.id, sha256=digest)


def fetch(doc, obj):
    try:
        with storage_time("document", "get"):
            with closing(client().get_object(**location(doc))["Body"]) as body:
                data = body.read(doc.size + 1)
        if len(data) == doc.size and hashlib.sha256(data).hexdigest() == obj.sha256:
            return data
    except Exception:
        raise StorageError("Object read failed") from None
    raise StorageError("Document integrity check failed")


def read(db, doc):
    obj = db.get(DocumentObject, doc.id)
    if obj:
        try:
            return fetch(doc, obj)
        except StorageError:
            pass
    original = db.get(DocumentFile, doc.id)
    if original and (not obj or hashlib.sha256(original.content).hexdigest() == obj.sha256):
        return original.content
    raise StorageError("Document unavailable")


def migrate():
    if not os.getenv("CADENCE_S3_BUCKET"):
        raise StorageError("Set CADENCE_S3_BUCKET before migration")
    for table in (DocumentObject.__table__, VectorJob.__table__):
        table.create(engine, checkfirst=True)
    with SessionLocal() as db:
        ids = db.query(DocumentFile.document_id).outerjoin(
            DocumentObject, DocumentObject.document_id == DocumentFile.document_id
        ).filter(DocumentObject.document_id.is_(None)).all()
    for (doc_id,) in ids:
        with SessionLocal() as db:
            doc = db.get(ProjectDocument, doc_id)
            if not doc or db.get(DocumentObject, doc_id):
                continue
            content = db.get(DocumentFile, doc_id).content
            obj = store(doc, content)
            if fetch(doc, obj) != content:
                raise StorageError("Verification failed")
            db.add(obj)
            db.commit()
    print("Verified legacy copies:", len(ids))


if __name__ == "__main__":
    migrate()
