"""Workspace-scoped metadata for successful project and document actions."""
from datetime import timezone

from sqlalchemy import Column, DateTime, Index, Integer, String

import deps
from database import Base
from models import utcnow


class ProjectAuditEvent(Base):
    __tablename__ = "project_audit_events"
    __table_args__ = (Index("ix_project_audit_events_workspace_id_event_id", "workspace_id", "id"),)

    id = Column(Integer, primary_key=True)
    workspace_id = Column(Integer, nullable=False)
    actor_id = Column(Integer, nullable=False)
    project_id = Column(Integer, nullable=False)
    document_id = Column(String(36))
    action = Column(String(40), nullable=False)
    created_at = Column(DateTime, nullable=False, default=utcnow)


def record(ctx: deps.Context, action: str, project_id: int, *, document_id: str | None = None):
    """Append to the caller's transaction so mutation and audit commit together."""
    ctx.db.add(ProjectAuditEvent(
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        action=action,
        project_id=project_id,
        document_id=document_id,
    ))


def page(ctx: deps.Context, before_id: int | None, limit: int):
    query = ctx.db.query(ProjectAuditEvent).filter(ProjectAuditEvent.workspace_id == ctx.workspace.id)
    if before_id is not None:
        query = query.filter(ProjectAuditEvent.id < before_id)
    rows = query.order_by(ProjectAuditEvent.id.desc()).limit(limit + 1).all()
    visible = rows[:limit]
    return {
        "events": [{
            "id": event.id,
            "actor_id": event.actor_id,
            "project_id": event.project_id,
            "document_id": event.document_id,
            "action": event.action,
            "created_at": event.created_at.replace(tzinfo=timezone.utc).isoformat(),
        } for event in visible],
        "next_before_id": visible[-1].id if len(rows) > limit else None,
    }
