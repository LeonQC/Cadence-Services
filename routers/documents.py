"""Authenticated project PDF upload, preview, and page search."""
import re
from datetime import timezone
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import case, or_

import deps
import project_audit
import document_storage
from project_access import project_context
from document_models import DocumentEvent, DocumentPage, ProjectDocument
from document_pdf import MAX_BYTES
from document_formats import TYPES, suffix

router = APIRouter(prefix="/api/projects/{project_id}", tags=["documents"])


def metadata(document):
    return {"id": document.id, "name": document.name, "size": document.size,
            "status": document.status, "page_count": document.page_count, "error": document.error,
            "created_at": document.created_at.replace(tzinfo=timezone.utc).isoformat()}


@router.get("/documents")
def list_documents(project_id: int, ctx: deps.Context = Depends(project_context)):
    documents = (ctx.db.query(ProjectDocument).filter_by(project_id=project_id)
                 .order_by(ProjectDocument.created_at.desc(), ProjectDocument.id).limit(100))
    return {"documents": [metadata(document) for document in documents]}


@router.post("/documents", status_code=202)
async def upload_document(project_id: int, request: Request,
                          filename: str = Query(min_length=1, max_length=255),
                          ctx: deps.Context = Depends(project_context)):
    name = filename.replace(chr(92), "/").split("/")[-1].strip()
    if any(ord(char) < 32 for char in name) or suffix(name) not in TYPES:
        raise HTTPException(415, "Choose a PDF, DOCX, XLSX, TXT, CSV or Markdown file")
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > MAX_BYTES:
            raise HTTPException(413, "Document exceeds the 10 MiB upload limit")
        content.extend(chunk)
    if not content:
        raise HTTPException(415, "File is empty")
    if suffix(name) in ("docx","xlsx") and not content.startswith(b"PK"):
        raise HTTPException(415, "Invalid Office file")
    if suffix(name) == "pdf" and not content.startswith(b"%PDF-"):
        raise HTTPException(415, "The file is not a PDF")

    document = ProjectDocument(id=str(uuid4()), project_id=project_id, name=name, size=len(content))
    try:
        stored = document_storage.store(document, bytes(content))
    except document_storage.StorageError:
        raise HTTPException(503, "Document storage unavailable") from None
    ctx.db.add(document)
    ctx.db.flush()
    ctx.db.add_all([
        stored,
        DocumentEvent(id=str(uuid4()), document_id=document.id,
                      workspace_id=ctx.workspace.id, project_id=project_id),
    ])
    project_audit.record(ctx, "document.upload", project_id, document_id=document.id)
    ctx.db.commit()
    return metadata(document)


@router.get("/documents/{document_id}/file")
def document_file(project_id: int, document_id: UUID, ctx: deps.Context = Depends(project_context)):
    row = ctx.db.query(ProjectDocument).filter_by(project_id=project_id, id=str(document_id)).first()
    if row is None:
        raise HTTPException(404, "Document not found")
    try:
        content = document_storage.read(ctx.db, row)
    except document_storage.StorageError:
        raise HTTPException(503, "Document storage unavailable") from None
    name = row.name
    project_audit.record(ctx, "document.open", project_id, document_id=str(document_id))
    ctx.db.commit()
    disposition = "inline" if suffix(name)=="pdf" else "attachment"
    return Response(content, media_type=TYPES[suffix(name)], headers={
        "Content-Disposition": disposition + "; filename*=UTF-8''" + quote(row.name, safe=""),
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    })


def excerpt(text, terms):
    normalized = text.lower()
    matches = [normalized.find(term.lower()) for term in terms]
    hit = min((index for index in matches if index >= 0), default=0)
    start, end = max(0, hit - 65), min(len(text), hit + 175)
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


@router.get("/document-search")
def search_documents(project_id: int, q: str = Query(min_length=2, max_length=160),
                     ctx: deps.Context = Depends(project_context)):
    phrase = " ".join(q.split())
    terms = list(dict.fromkeys(re.findall(r"[^\W_]+", phrase)))[:10]
    if not terms:
        return {"hits": []}
    matches = [DocumentPage.text.icontains(term, autoescape=True) for term in terms]
    rank = case((DocumentPage.text.icontains(phrase, autoescape=True), 3), else_=0)
    for match in matches:
        rank += case((match, 1), else_=0)
    results = (ctx.db.query(DocumentPage, ProjectDocument.name)
               .join(ProjectDocument, ProjectDocument.id == DocumentPage.document_id)
               .filter(ProjectDocument.project_id == project_id, ProjectDocument.status == "ready", or_(*matches))
               .order_by(rank.desc(), ProjectDocument.name, DocumentPage.document_id, DocumentPage.number)
               .limit(20))
    hits = [{"document_id": page.document_id, "name": name, "page": page.number,
             "snippet": excerpt(page.text, [phrase, *terms])} for page, name in results]
    project_audit.record(ctx, "document.search", project_id)
    ctx.db.commit()
    return {"hits": hits}
