"""Project-scoped search over the existing issue and document stores."""
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field

import deps
from cadence_trace import span
import knowledge_answer
import knowledge_search
import models
import project_audit
import rag_client
from project_access import project_context, require_project

router = APIRouter(prefix="/api/projects/{project_id}", tags=["knowledge"])


class KnowledgeQuery(BaseModel):
    compare: bool = False
    query: str = Field(min_length=2, max_length=400)


@router.post("/knowledge-search")
def search(project_id: int, data: KnowledgeQuery, response: Response,
           ctx: deps.Context = Depends(project_context)):
    result = knowledge_search.search(ctx.db, project_id, data.query)
    project_audit.record(ctx, "knowledge.search", project_id)
    ctx.db.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.post("/knowledge-answer")
def answer(project_id: int, data: KnowledgeQuery, response: Response,
           ctx: deps.Context = Depends(project_context)):
    with span("project.answer") as active:
        if active:
            response.headers["X-Trace-Id"] = format(active.get_span_context().trace_id, "032x")
        result = None if data.compare else knowledge_answer.lookup_email(ctx.db, project_id, data.query)
        if result is None:
            result = generate_answer(ctx, project_id, data.query, data.compare)
        if active:
            active.set_attribute("cadence.status", result["status"])
            active.set_attribute("cadence.citations", len(result["sources"]))
    project_audit.record(ctx, "knowledge.answer", project_id)
    ctx.db.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return result


def generate_answer(ctx, project_id, query, compare=False):
    vector = []
    scope = (ctx.workspace.id, project_id, ctx.user.id)
    cache = "off"
    with span("project.retrieve", "RETRIEVER") as active:
        retrieval = knowledge_search.search(ctx.db, project_id, query, vector_out=vector)
        if active:
            active.set_attribute("cadence.mode", retrieval["mode"])
            active.set_attribute("cadence.ranking", retrieval.get("ranking", "none"))
            active.set_attribute("cadence.matches", len(retrieval["hits"]))
    hits = [hit for hit in retrieval["hits"] if hit["snippet"].strip()]
    if compare:
        distinct = {}
        for hit in hits:
            distinct.setdefault((hit["kind"], hit["source_id"]), hit)
        hits = list(distinct.values())[:3]
    evidence = dict(enumerate(hits[:knowledge_answer.MAX_EVIDENCE], 1))
    draft = knowledge_answer.AnswerDraft(status="insufficient_evidence", statements=[])
    sources = {}
    if evidence:
        # Release the read transaction during the external request.
        ctx.db.rollback()
        try:
            draft, cache = rag_client.generate(scope, query, evidence, vector, compare)
        except knowledge_answer.AnswerNotConfigured:
            raise HTTPException(503, "AI answers are not configured. You can still search project issues and documents.") from None
        except knowledge_answer.AnswerUnavailable:
            raise HTTPException(502, "An AI answer is unavailable. Try again or search project sources directly.") from None
        membership = ctx.db.query(models.WorkspaceMember.user_id).filter_by(
            workspace_id=ctx.workspace.id, user_id=ctx.user.id,
        ).first()
        if membership is None:
            raise HTTPException(404, "Project not found")
        require_project(ctx, project_id)
        with span("project.verify"):
            sources = knowledge_answer.current_sources(ctx.db, project_id, evidence, draft)
        if draft.status == "answered" and not sources:
            draft = knowledge_answer.AnswerDraft(status="insufficient_evidence", statements=[])
    return {**draft.model_dump(), "sources": list(sources.values()), "cache": cache, "retrieval_mode": retrieval["mode"]}

def suggest_focus(ctx, project_id, risks):
    """Only surface a reference to a listed issue, never free-form risk claims."""
    evidence = {
        i: {"kind": "issue", "source_id": item["identifier"], "identifier": item["identifier"],
            "page": None, "title": item["title"] or "",
            "snippet": f"{item['identifier']} {item['title']} ({', '.join(item['flags'])})"}
        for i, item in enumerate(risks, 1)
    }
    scope = ctx.workspace.id, project_id, ctx.user.id
    ctx.db.rollback()
    try:
        draft, _ = rag_client.generate(scope,
            "Which issue needs attention first? Copy the issue identifier of the most urgent overdue or unassigned issue.",
            evidence, [], False)
    except (knowledge_answer.AnswerUnavailable, knowledge_answer.AnswerNotConfigured):
        return None
    if not draft.statements:
        return None
    choice = draft.statements[0].citations[0].source_id
    return evidence[choice]["identifier"]


@router.get("/weekly-report")
def weekly_report(project_id: int, response: Response, focus: bool = False,
                  ctx: deps.Context = Depends(project_context)):
    report = weekly_snapshot(ctx, project_id)
    selected = None
    if focus and report["risks"]:
        selected = suggest_focus(ctx, project_id, report["risks"])
        if not ctx.db.query(models.WorkspaceMember.user_id).filter_by(
                workspace_id=ctx.workspace.id, user_id=ctx.user.id).first():
            raise HTTPException(404, "Project not found")
        current = weekly_snapshot(ctx, project_id)
        if current["risks"] != report["risks"]:
            selected = None
        report = current
    project_audit.record(ctx, "knowledge.weekly", project_id)
    ctx.db.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return {**report, "focus": selected}


def weekly_snapshot(ctx, project_id):
    """Rolling seven days in UTC, plus open risks at the time of the request."""
    now = models.utcnow()
    since = now - timedelta(days=7)
    today = now.date()
    project = require_project(ctx, project_id)
    issue = models.Todos
    issues = (ctx.db.query(issue, models.Team.key).join(models.Team, models.Team.id == issue.team_id)
              .filter(issue.project_id == project.id, issue.team_id == project.team_id)
              .order_by(issue.due_date.asc().nullslast(), issue.id))
    counts = dict(created=0, completed=0, active=0, overdue=0, due_soon=0, unassigned=0)
    risks, completed = [], []
    for row, key in issues.yield_per(100):
        item = {"identifier": f"{key}-{row.number}", "title": row.title, "due": row.due_date}
        if row.created_at and since <= row.created_at <= now:
            counts["created"] += 1
        if row.status == "done" and row.completed_at and since <= row.completed_at <= now:
            counts["completed"] += 1
            if len(completed) < 8:
                completed.append(item)
        if row.status in {"done", "canceled", "cancelled", "duplicate"}:
            continue
        counts["active"] += 1
        flags = []
        if row.due_date and row.due_date < today:
            flags.append("overdue")
        elif row.due_date and row.due_date <= today + timedelta(days=3):
            flags.append("due_soon")
        if not row.assignee_id:
            flags.append("unassigned")
        for flag in flags:
            counts[flag] += 1
        if flags and len(risks) < 8:
            risks.append({**item, "flags": flags})
    return {"since": since.isoformat() + "Z", "as_of": now.isoformat() + "Z",
            "counts": counts, "risks": risks, "completed": completed}
