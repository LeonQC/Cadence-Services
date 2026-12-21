"""Check RustFS attachments or copy them to an existing private AWS bucket."""
import argparse
import base64
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
import hashlib
import os
import re
import sys

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

import comment_storage
import document_storage
from database import SessionLocal
from document_formats import MAX_BYTES, TYPES, suffix
from document_models import DocumentFile, DocumentObject, ProjectDocument
from models import CommentFile


@dataclass(frozen=True)
class Attachment:
    key: str
    size: int
    digest: str
    mime: str


def inventory(db):
    docs = db.query(ProjectDocument, DocumentObject.sha256, DocumentFile.document_id).outerjoin(
        DocumentObject, DocumentObject.document_id == ProjectDocument.id)
    docs = docs.outerjoin(DocumentFile, DocumentFile.document_id == ProjectDocument.id)
    for doc, digest, legacy in docs.yield_per(100):
        if digest is None and legacy is None:
            raise ValueError(f"Missing storage record for document {doc.id}")
        if digest is None:
            yield None
            continue
        yield Attachment(document_storage.location(doc)["Key"], doc.size,
                         digest, TYPES[suffix(doc.name)])
    files = db.query(CommentFile.id, CommentFile.size, CommentFile.sha256,
                     CommentFile.content.isnot(None).label("inline"))
    for file in files.yield_per(100):
        yield None if file.inline else Attachment(
            comment_storage.location(file)["Key"], file.size, file.sha256,
            "application/octet-stream")


def checked_read(client, location, item):
    with closing(client.get_object(**location)["Body"]) as stream:
        data = stream.read(item.size + 1)
    if len(data) != item.size or hashlib.sha256(data).hexdigest() != item.digest:
        raise ValueError("Integrity failure")
    return data


def transfer(item, source, bucket, destination=None, target=None, apply=False):
    if not 0 < item.size <= MAX_BYTES:
        raise ValueError("Unexpected size")
    data = checked_read(source, dict(Bucket=bucket, Key=item.key), item)
    if destination is None:
        if apply or target:
            raise ValueError("Missing destination")
        return "source_verified"
    location = dict(target, Key=item.key)
    result = "verified"
    if apply:
        try:
            destination.put_object(**location, Body=data, ContentType=item.mime,
                                   ChecksumSHA256=base64.b64encode(bytes.fromhex(item.digest)).decode(),
                                   IfNoneMatch="*")
            result = "copied"
        except ClientError as exc:
            if exc.response["Error"]["Code"] not in ("PreconditionFailed", "412"):
                raise
            result = "already_present"
    checked_read(destination, location, item)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--verify", action="store_true")
    parser.add_argument("--bucket")
    parser.add_argument("--owner")
    parser.add_argument("--region")
    args = parser.parse_args()
    bucket = os.getenv("CADENCE_S3_BUCKET")
    if not (os.getenv("TODOAPP_DATABASE_URL") and os.getenv("CADENCE_S3_ENDPOINT") and bucket):
        parser.error("Explicit source database, bucket and RustFS endpoint required")
    destination = target = None
    if args.apply or args.verify:
        if not (args.bucket and args.region and re.fullmatch("[0-9]{12}", args.owner or "")):
            parser.error("Provide --bucket, --region and --owner (AWS account ID)")
        target = dict(Bucket=args.bucket, ExpectedBucketOwner=args.owner)
        destination = boto3.Session().client("s3", region_name=args.region, config=Config(
            ignore_configured_endpoint_urls=True, retries={"mode": "standard", "total_max_attempts": 4}))
    elif args.bucket or args.region or args.owner:
        parser.error("Specify --verify or --apply for an AWS destination")
    source = document_storage.client()
    counts = Counter()
    with SessionLocal() as db:
        for item in inventory(db):
            if item is None:
                counts["database_only"] += 1
                continue
            try:
                result = transfer(item, source, bucket, destination, target, args.apply)
                counts[result] += 1
                counts["bytes_verified"] += item.size
            except Exception as exc:
                counts["failed"] += 1
                reason = exc.response["Error"]["Code"] if isinstance(exc, ClientError) else type(exc).__name__
                print(f"Failed {item.key} ({reason})", file=sys.stderr)
    print(dict(counts) or "No attachments found")
    return int(bool(counts["failed"]))


if __name__ == "__main__":
    sys.exit(main())
