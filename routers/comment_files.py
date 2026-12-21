"""Issue comment attachments. Storage keys never come from the browser."""
import hashlib
import logging
import os
from cadence_metrics import storage_time
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile

import deps
import document_storage
from comment_storage import location, read_file
from document_formats import TYPES, suffix
import models
from routers.issues import issue_or_none

router = APIRouter(prefix="/api/issues/{identifier}/comments")
LIMIT = 10 * 1024 * 1024


def discard(files):
    for file in files:
        if file.content is None:
            try:
                with storage_time("comment", "delete"):
                    document_storage.client().delete_object(**location(file))
            except Exception:
                logging.warning("Comment object cleanup pending for %s", file.id)


def metadata(file):
    enabled = os.getenv("CADENCE_RETRIEVAL_SPLIT") == "1" and suffix(file.name) in TYPES
    return {"id": file.id, "name": file.name, "size": file.size,
            "index_status": "pending" if enabled else "download"}


@router.post("/files", status_code=201)
def upload(identifier: str, files: list[UploadFile] = File(...),
           body: str = Form("", max_length=10000), parent_id: int | None = Form(None),
           ctx: deps.Context = Depends(deps.require_workspace)):
    from routers.api import comment_json
    issue = issue_or_none(ctx, identifier)
    if not issue:
        raise HTTPException(404, "Issue not found")
    if parent_id is not None and not ctx.db.query(models.IssueComment).filter_by(
            id=parent_id, issue_id=issue.id, parent_id=None).first():
        raise HTTPException(404, "Comment thread not found")
    if not 1 <= len(files) <= 5:
        raise HTTPException(422, "Choose up to five files")
    comment = models.IssueComment(issue_id=issue.id, author_id=ctx.user.id,
                                  body=body.strip(), parent_id=parent_id)
    remaining = LIMIT
    objects = []
    for source in files:
        name = (source.filename or "").replace("\\", "/").split("/")[-1].strip()
        if not name.isprintable() or not name or name in (".", "..") or len(name) > 240:
            raise HTTPException(422, "Invalid file name")
        data = source.file.read(remaining + 1)
        if not data:
            raise HTTPException(422, "Empty files are not supported")
        remaining -= len(data)
        if remaining < 0:
            raise HTTPException(413, "Files exceed 10 MB in total")
        file = models.CommentFile(id=str(uuid4()), name=name, size=len(data),
                                  sha256=hashlib.sha256(data).hexdigest())
        comment.files.append(file)
        objects.append((file, data))
    saved = []
    try:
        for file, data in objects:
            if os.getenv("CADENCE_S3_BUCKET"):
                saved.append(file)
                with storage_time("comment", "put"):
                    document_storage.client().put_object(**location(file), Body=data,
                                                          ContentType="application/octet-stream")
            else:
                file.content = data
        ctx.db.add(comment)
        ctx.db.flush()
        result = comment_json(comment)
        ctx.db.commit()
        return result
    except Exception:
        ctx.db.rollback()
        discard(saved)
        raise HTTPException(503, "Upload failed. Retry your comment.") from None


@router.get("/files/{file_id}")
def download(identifier: str, file_id: str, ctx: deps.Context = Depends(deps.require_workspace)):
    issue = issue_or_none(ctx, identifier)
    file = issue and ctx.db.query(models.CommentFile).join(models.IssueComment).filter(
        models.IssueComment.issue_id == issue.id, models.CommentFile.id == file_id).first()
    if not file:
        raise HTTPException(404, "File not found")
    data = read_file(file)
    return Response(data, media_type="application/octet-stream", headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(file.name, safe=""),
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})
