"""Workspace-scoped GitHub integration and durable webhook deliveries."""
from sqlalchemy import (BigInteger, Boolean, Column, DateTime, ForeignKey,
                        Integer, JSON, String, Text, UniqueConstraint)
from sqlalchemy.orm import relationship

from database import Base
from models import Todos, utcnow

DEFAULT_FORMAT = "{issue_id}-{title}"
WORKFLOW = {"branch": "in_progress", "draft": "in_progress", "review": "in_review",
            "approved": "ready_to_merge", "merged": "done"}


class Installation(Base):
    __tablename__ = "github_installations"

    id = Column(BigInteger, primary_key=True, autoincrement=False)
    workspace_id = Column(Integer, ForeignKey("workspaces.id"), nullable=False, index=True)
    login = Column(String(120))
    account_type = Column(String(20))
    status = Column(String(20), nullable=False, default="active")
    permissions = Column(JSON, default=dict, nullable=False)
    legacy_target = Column(String(255))


class Repository(Base):
    __tablename__ = "github_repositories"
    __table_args__ = (UniqueConstraint("installation_id", "github_id"),)

    id = Column(Integer, primary_key=True)
    installation_id = Column(BigInteger, ForeignKey("github_installations.id"), nullable=False, index=True)
    github_id = Column(BigInteger, nullable=False)
    name = Column(String(255), nullable=False)
    default_branch = Column(String(255), nullable=False)
    private = Column(Boolean, nullable=False, default=True)
    authorized = Column(Boolean, nullable=False, default=True)
    enabled = Column(Boolean, nullable=False, default=False)
    # Keep a deleted scope restrictive until an administrator remaps it.
    team_id = Column(Integer)
    project_id = Column(Integer)
    installation = relationship(Installation)


class Preferences(Base):
    __tablename__ = "github_preferences"

    workspace_id = Column(Integer, ForeignKey("workspaces.id"), primary_key=True)
    branch_format = Column(String(150), nullable=False, default=DEFAULT_FORMAT)
    link_commits = Column(Boolean, nullable=False, default=True)
    backlinks = Column(Boolean, nullable=False, default=False)


class TeamWorkflow(Base):
    __tablename__ = "github_team_workflows"

    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), primary_key=True)
    statuses = Column(JSON, nullable=False)
    branches = Column(JSON, nullable=False)


class Account(Base):
    __tablename__ = "github_accounts"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    github_id = Column(BigInteger, nullable=False, unique=True)
    login = Column(String(120), nullable=False)
    credential = Column(Text, nullable=False)
    refresh_credential = Column(Text)
    expires_at = Column(DateTime)


class Authorization(Base):
    __tablename__ = "github_authorizations"

    state_hash = Column(String(64), primary_key=True)
    user_id = Column(Integer, nullable=False)
    workspace_id = Column(Integer, nullable=False)
    installation_id = Column(BigInteger)
    flow = Column(String(20), nullable=False)
    expires_at = Column(DateTime, nullable=False, index=True)


class PullRequest(Base):
    __tablename__ = "github_pull_requests"
    __table_args__ = (UniqueConstraint("repository_id", "number"),)

    id = Column(Integer, primary_key=True)
    repository_id = Column(Integer, ForeignKey("github_repositories.id"), nullable=False, index=True)
    number = Column(Integer, nullable=False)
    title = Column(Text, nullable=False)
    head_branch = Column(String(255), nullable=False)
    base_branch = Column(String(255), nullable=False)
    head_sha = Column(String(64), nullable=False, index=True)
    state = Column(String(24), nullable=False)
    review = Column(String(24), nullable=False, default="pending")
    checks = Column(String(24), nullable=False, default="unknown")
    changed_files = Column(Integer)
    additions = Column(Integer)
    deletions = Column(Integer)
    updated_at = Column(DateTime, nullable=False, default=utcnow)

    repository = relationship(Repository)


class PullLink(Base):
    __tablename__ = "github_pull_links"

    pull_id = Column(Integer, ForeignKey("github_pull_requests.id", ondelete="CASCADE"), primary_key=True)
    issue_id = Column(Integer, ForeignKey("todos.id", ondelete="CASCADE"), primary_key=True, index=True)
    kind = Column(String(20), nullable=False)

    pull = relationship(PullRequest)
    issue = relationship("Todos")


Todos.github_pull_links = relationship(PullLink, cascade="all, delete-orphan", overlaps="issue")


class Delivery(Base):
    __tablename__ = "github_deliveries"

    guid = Column(String(64), primary_key=True)
    workspace_id = Column(Integer, nullable=False, index=True)
    installation_id = Column(BigInteger, nullable=False)
    event = Column(String(48), nullable=False)
    payload = Column(JSON)
    state = Column(String(16), nullable=False, default="queued")
    attempts = Column(Integer, nullable=False, default=0)
    error = Column(String(160))
    available_at = Column(DateTime, nullable=False, default=utcnow, index=True)
    received_at = Column(DateTime, nullable=False, default=utcnow)
    finished_at = Column(DateTime)
