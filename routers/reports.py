"""Read-only, current-scope delivery reports. Calendar windows use UTC."""
from collections import Counter
from datetime import datetime, timedelta, timezone
import os
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from cadence_trace import span, trace_headers
from sqlalchemy import func

import deps
import models as m
from project_access import require_project

router = APIRouter(prefix="/api/teams/{team_key}/reports", tags=["reports"])
Scope = Literal["team", "project", "cycle"]


def snapshot(ctx, key, scope, ref):
    db = ctx.db
    team = deps.team_by_key(db, ctx.user.id, ctx.workspace.id, key)
    if not team:
        raise HTTPException(404, "Team not found")
    today = datetime.now(timezone.utc).date()
    start, end = today - timedelta(days=6), today
    target, name = None, team.name
    rows = db.query(m.Todos).filter_by(team_id=team.id)
    if scope == "project":
        project = require_project(ctx, ref)
        if project.team_id != team.id:
            raise HTTPException(404, "Project not found")
        name, target = project.name, project.target_date
        rows = rows.filter_by(project_id=ref)
    elif scope == "cycle":
        cycle = db.query(m.Cycle).filter_by(team_id=team.id, id=ref).first()
        if not cycle:
            raise HTTPException(404, "Cycle not found")
        name, start, end = cycle.name, cycle.starts_on, cycle.ends_on
        target = end
        rows = rows.filter_by(cycle_id=ref)
    elif ref != team.id:
        raise HTTPException(404, "Team not found")

    issues = rows.order_by(m.Todos.number).all()
    active = [i for i in issues if i.status not in ("done", "canceled")]
    loads = dict(db.query(m.Todos.assignee_id, func.count(m.Todos.id)).filter(
        m.Todos.team_id == team.id, m.Todos.status.notin_(["done", "canceled"])
    ).group_by(m.Todos.assignee_id).all())
    members = db.query(m.Users.id, m.Users.username).join(
        m.TeamMember, m.TeamMember.user_id == m.Users.id
    ).filter(m.TeamMember.team_id == team.id, m.Users.is_active.is_(True)).order_by(m.Users.id).all()
    projected = {uid: loads.get(uid, 0) for uid, _ in members}
    names = dict(members)
    workload = [dict(name=user, count=projected[uid]) for uid, user in members]
    suggestions = []
    for i in sorted(active, key=lambda x: (x.due_date or today.max, x.id)):
        if i.assignee_id is None and projected:
            uid = min(projected, key=projected.get)
            suggestions.append(dict(identifier=i.identifier, candidate=names[uid],
                                    open_count=loads.get(uid, 0)))
            projected[uid] += 1

    def in_period(t):
        return bool(t and start <= t.date() <= min(today, end))

    def item(i):
        return dict(identifier=i.identifier, title=i.title, status=i.status, due=i.due_date)

    overdue = [item(i) for i in active if i.due_date and i.due_date < today]
    soon = [item(i) for i in active if i.due_date and today <= i.due_date <= today + timedelta(days=3)]
    unassigned = [item(i) for i in active if i.assignee_id is None]
    completed = [item(i) for i in issues if i.status == "done" and in_period(i.completed_at)]
    created = [item(i) for i in issues if in_period(i.created_at)]
    missed = bool(active and target and target < today)
    near = bool(active and target and today <= target <= today + timedelta(days=3))
    return dict(name=name, start=start, end=end, as_of=today, target=target,
                risk="High" if missed or overdue else "Watch" if near or soon or unassigned else "No flags",
                missed=missed, near=near, total=len(issues), remaining=len(active),
                statuses=dict(Counter(i.status for i in issues)), workload=workload,
                suggestions=suggestions, overdue=overdue, soon=soon, unassigned=unassigned,
                completed=completed, created=created, open_items=[item(i) for i in active])


@router.get("/{scope}/{ref}")
def report(team_key: str, scope: Scope, ref: int, ctx: deps.Context = Depends(deps.require_workspace)):
    return snapshot(ctx, team_key, scope, ref)


@router.post("/{scope}/{ref}/focus")
def focus(team_key: str, scope: Scope, ref: int, response: Response, ctx: deps.Context = Depends(deps.require_workspace)):
    with span("report.focus") as active:
        if active:
            response.headers["X-Trace-Id"] = format(active.get_span_context().trace_id, "032x")
            active.set_attribute("cadence.scope", scope)
        result = _focus(team_key, scope, ref, ctx)
        if active:
            active.set_attribute("cadence.mode", result["mode"])
        return result


def _focus(team_key, scope, ref, ctx):
    with span("report.snapshot", "TOOL"):
        data = snapshot(ctx, team_key, scope, ref)
    options = {}
    for group in ("overdue", "soon", "unassigned", "open_items"):
        for row in data[group]:
            options.setdefault(row["identifier"], group)
    if not options:
        return dict(mode="empty")
    candidates = list(options)[:12]
    items = {x["identifier"]: x for x in data["open_items"]}
    reasons = {x["identifier"]: x["open_count"] for x in data["suggestions"]}
    facts = [dict(index=k, issue=items[key]["title"][:100], status=items[key]["status"],
                  flag=options[key], proposed_owner_open_count=reasons.get(key))
             for k, key in enumerate(candidates)]
    # Release the DB connection while the model runs. Re-read before returning advice.
    ctx.db.commit()
    url = os.getenv("CADENCE_RAG_URL", "").rstrip("/")
    secret = os.getenv("CADENCE_RAG_SECRET", "")
    action = "check_blockers"
    choice, mode = 0, "rules"
    if url and len(secret) >= 32:
        try:
            res = httpx.post(url+"/internal/focus", json=facts, timeout=80, trust_env=False,
                             headers={**trace_headers(), "Authorization": "Bearer "+secret})
            res.raise_for_status()
            result = res.json()
            index = result["index"]
            if type(index) is int and 0 <= index < len(candidates) and options[candidates[index]] == options[candidates[0]]:
                allowed = {"review_scope", "check_blockers"}
                if candidates[index] in reasons:
                    allowed.add("confirm_owner")
                if items[candidates[index]]["status"] == "in_review":
                    allowed.add("request_review")
                if result.get("action") in allowed:
                    choice, mode, action = index, "ai", result["action"]
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            pass
    current = snapshot(ctx, team_key, scope, ref)
    if data != current:
        raise HTTPException(409, "Report changed. Refresh to try again.")
    key = candidates[choice]
    return dict(mode=mode, action=action, identifier=key, flag=options[key], report=current)
