"""Comment object reads shared by API and indexer without loading authentication."""
import hashlib
import os
from fastapi import HTTPException
from cadence_metrics import storage_time
import document_storage


def location(file):
    return dict(Bucket=os.environ["CADENCE_S3_BUCKET"], Key=f"comments/{file.id}")


def read_file(file):
    data = file.content
    if data is None:
        try:
            with storage_time("comment", "get"):
                with document_storage.client().get_object(**location(file))["Body"] as stream:
                    data = stream.read(file.size + 1)
        except Exception:
            raise HTTPException(503, "File unavailable") from None
    if len(data) != file.size or hashlib.sha256(data).hexdigest() != file.sha256:
        raise HTTPException(503, "File integrity check failed")
    return data
