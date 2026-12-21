"""Project visibility rules shared by write, read, and retrieval endpoints."""
from fastapi import Depends, HTTPException

import deps
import models


def visible_projects(ctx: deps.Context):
    return (ctx.db.query(models.Project)
            .join(models.Team, models.Team.id == models.Project.team_id)
            .join(models.TeamMember, models.TeamMember.team_id == models.Team.id)
            .filter(models.Team.workspace_id == ctx.workspace.id,
                    models.TeamMember.user_id == ctx.user.id))


def require_project(ctx: deps.Context, project_id: int):
    project = visible_projects(ctx).filter(models.Project.id == project_id).first()
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


def project_context(project_id: int, ctx: deps.Context = Depends(deps.require_workspace)):
    require_project(ctx, project_id)
    return ctx


def validate_project_lead(ctx: deps.Context, team_id: int, lead_id: int | None):
    if lead_id is None:
        return
    member = ctx.db.query(models.TeamMember.user_id).filter_by(team_id=team_id, user_id=lead_id).first()
    if member is None:
        raise HTTPException(status_code=422, detail="Project lead must be a member of the project team")
