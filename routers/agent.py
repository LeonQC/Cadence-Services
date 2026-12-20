"""Build read-only workspace context before calling the private AI service."""
import os
import re
from datetime import date
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from cadence_trace import span, trace_headers
from pydantic import BaseModel, Field
from sqlalchemy import Integer, or_
from sqlalchemy.orm import joinedload

import deps
import agent_corpus
import models as m
from document_models import ProjectDocument, DocumentPage
from routers.issues import issue_or_none

router = APIRouter(prefix="/api/agent")


class Turn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=3000)


class Chat(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    history: list[Turn] = Field(default_factory=list, max_length=8)
    kind: Literal["general", "workspace", "issue", "project", "document"] = "workspace"
    ref: str = Field(default="", max_length=100)
    workspace_id: int


def visible(ctx):
    ids = [t.id for t in deps.teams_for(ctx.db, ctx.user.id, ctx.workspace.id)]
    issues = ctx.db.query(m.Todos).filter(m.Todos.team_id.in_(ids))
    projects = ctx.db.query(m.Project).filter(m.Project.team_id.in_(ids))
    docs = ctx.db.query(ProjectDocument).filter(
        ProjectDocument.project_id.in_(projects.with_entities(m.Project.id)))
    return issues, projects, docs


@router.get("/references")
def references(q: str = "", ctx: deps.Context = Depends(deps.require_workspace)):
    issues, projects, docs = visible(ctx)
    term = q.strip()[:100]
    result = []
    if term:
        item = issue_or_none(ctx, term)
        if item:
            result.append(dict(kind="issue", ref=item.identifier, label=item.title))
        issues = issues.filter(m.Todos.title.ilike(f"%{term}%"))
        projects = projects.filter(m.Project.name.ilike(f"%{term}%"))
        docs = docs.filter(ProjectDocument.name.ilike(f"%{term}%"))
    for i in issues.options(joinedload(m.Todos.team)).order_by(m.Todos.updated_at.desc()).limit(12):
        if i.identifier and (not result or result[0]["ref"] != i.identifier):
            result.append(dict(kind="issue", ref=i.identifier, label=i.title))
    for kind, rows in [("project", projects), ("document", docs)]:
        result.extend(dict(kind=kind, ref=str(row.id), label=row.name) for row in rows.limit(12))
    return result


def context(ctx, data):
    if data.kind == "general":
        return [], []
    issues, projects, docs = visible(ctx)
    lines, refs = [], []
    def add(label, text, identifier=None):
        line = f"{label}: {text}"
        if sum(len(s)+1 for s in lines) >= 7450:
            return
        lines.append(line)
        refs.append(dict(label=label, identifier=identifier))

    question = data.question.strip()
    item = project = doc = None
    if data.kind == "issue":
        item = issue_or_none(ctx, data.ref)
        if not item:
            raise HTTPException(404, "Issue unavailable")
        issues = issues.filter_by(id=item.id)
    elif data.kind == "project":
        project = projects.filter_by(id=int(data.ref) if re.fullmatch(r"\d{1,9}", data.ref) else -1).first()
        if not project:
            raise HTTPException(404, "Project unavailable")
        add(project.name, (project.description or "")[:500] + " " + project.status)
        issues = issues.filter_by(project_id=project.id)
    elif data.kind == "document":
        doc = docs.filter_by(id=data.ref).first()
        if not doc:
            raise HTTPException(404, "Document unavailable")
        if doc.status != "ready":
            raise HTTPException(409, "Document is not indexed yet")
    hits = agent_corpus.search(ctx, question, issue=item, project=project, document=doc)
    for hit in hits[:6]:
        label = agent_corpus.label(hit)
        add(label, hit["snippet"][:600], hit["identifier"])
        if refs and refs[-1]["label"] == label:
            refs[-1].update(kind=hit["kind"], excerpt=hit["snippet"][:300])
    if doc:
        if not hits:
            for page in ctx.db.query(DocumentPage).filter_by(document_id=doc.id).order_by(DocumentPage.number).limit(3):
                add(agent_corpus.label(dict(title=doc.name,page=page.number,identifier=None)),page.text[:800])
        return lines, refs
    if item:
        comments = ctx.db.query(m.IssueComment).filter_by(issue_id=item.id).order_by(
            m.IssueComment.id.desc()).limit(5).all()
        for comment in reversed(comments):
            files = ", ".join(f.name for f in comment.files)
            lines.append(f"Comment: {comment.body[:350]} Files: {files[:200]}")
    elif not project:
        terms = [s for s in re.findall(r"[\w-]+", question.lower()) if len(s)>=2][:8]
        for p in projects.order_by(m.Project.updated_at.desc()).limit(6):
            add(p.name, f"{p.status} {(p.description or '')[:120]}")
        if terms:
            issues = issues.order_by(or_(*[m.Todos.title.ilike(f"%{s}%") for s in terms]).desc())
        for ident in re.findall(r"\b[A-Za-z][A-Za-z0-9]*-\d+\b", question)[:3]:
            found = issue_or_none(ctx, ident)
            if found:
                issues = issues.order_by(None).order_by((m.Todos.id == found.id).desc())

    lines.insert(0, f"Visible issues in scope: {issues.count()}. Only a sample follows.")
    for i in issues.options(joinedload(m.Todos.team), joinedload(m.Todos.assignee),
                            joinedload(m.Todos.cycle)).order_by(m.Todos.updated_at.desc()).limit(12):
        assignee = i.assignee.display_name if i.assignee else "Unassigned"
        cycle = i.cycle.name if i.cycle and i.cycle.team_id == i.team_id else "-"
        desc = (i.description or "")[:1500 if data.kind=="issue" else 110]
        add(i.identifier or "Issue", f"{i.title} | {i.status} | {assignee} | {cycle} | {desc}", i.identifier)
    return lines, refs


@router.post("/chat")
def chat(data: Chat, response: Response, ctx: deps.Context = Depends(deps.require_workspace)):
    with span("agent.chat", "AGENT") as active:
        if active:
            response.headers["X-Trace-Id"] = format(active.get_span_context().trace_id, "032x")
            active.set_attribute("cadence.scope", data.kind)
            active.set_attribute("cadence.history_count", len(data.history))
        return _chat(data, ctx)


def _chat(data, ctx):
    if ctx.workspace.id != data.workspace_id:
        raise HTTPException(409, "Workspace changed. Reload to continue.")
    if not data.question.strip():
        raise HTTPException(422, "Enter a question")
    url = os.getenv("CADENCE_RAG_URL", "").rstrip("/")
    secret = os.getenv("CADENCE_RAG_SECRET", "")
    if url not in ("http://ai:8100", "http://127.0.0.1:8100") or len(secret) < 32:
        raise HTTPException(503, "Agent service is not configured")
    with span("agent.context", "RETRIEVER") as retrieval:
        lines, refs = context(ctx, data)
        if retrieval:
            retrieval.set_attribute("cadence.reference_count", len(refs))
    # Do not hold a PostgreSQL connection while the model generates text.
    ctx.db.close()
    payload = dict(question=data.question, history=[x.model_dump() for x in data.history],
                   context="\n".join(lines)[:7500], today=str(date.today()))
    try:
        res = httpx.post(url+"/internal/chat", json=payload, trust_env=False, timeout=110,
                         headers={**trace_headers(), "Authorization": "Bearer " + secret})
        res.raise_for_status()
        return {"answer": res.json()["answer"], "references": refs}
    except (httpx.HTTPError, KeyError, ValueError):
        raise HTTPException(503, "Agent unavailable. Check the model gateway and retry.") from None
