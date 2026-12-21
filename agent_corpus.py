"""Agent corpus. Positive scope IDs denote projects, negative IDs denote teams."""
from sqlalchemy import String, cast, func, literal, union_all

import deps
import knowledge_search as ks
import models as m
from document_models import CommentPage
from project_access import visible_projects


def team_sources(db, team_ids, *, project=None, issue=None):
    t, c, f, page = m.Todos, m.IssueComment, m.CommentFile, CommentPage
    identifier = m.Team.key + literal("-") + cast(t.number, String)
    common = db.query(t).join(m.Team, m.Team.id == t.team_id).filter(t.team_id.in_(team_ids))
    if issue is not None:
        common = common.filter(t.id == issue)
    if project is not None:
        common = common.filter(t.project_id == project)
    tasks = common.filter(t.project_id.is_(None)).with_entities(
        literal("issue").label("kind"), cast(t.id, String).label("source_id"), literal(0).label("page"),
        t.title.label("title"), identifier.label("identifier"),
        (func.coalesce(t.title,"")+literal("\n")+func.coalesce(t.description,"")).label("body"))
    comments = common.join(c,c.issue_id==t.id)
    notes = comments.filter(c.body!="").with_entities(
        literal("comment"), cast(c.id,String), literal(0), literal("Comment #")+cast(c.id,String),
        identifier, c.body)
    files = comments.join(f,f.comment_id==c.id).join(page,page.file_id==f.id).filter(
        page.number>0).with_entities(literal("attachment"), f.id, page.number, f.name, identifier, page.text)
    return union_all(tasks.statement,notes.statement,files.statement).cte("team_corpus")


def search(ctx, query, *, issue=None, project=None, document=None):
    db = ctx.db
    teams = [team.id for team in deps.teams_for(db,ctx.user.id,ctx.workspace.id)]
    projects = [p.id for p in visible_projects(ctx)]
    if issue:
        teams = [i for i in teams if i == issue.team_id]
        projects = [i for i in projects if i == issue.project_id]
    if project:
        teams = [i for i in teams if i == project.team_id]
        projects = [i for i in projects if i == project.id]
    if document:
        projects = [i for i in projects if i == document.project_id]
        teams = []
    scopes = projects + [-i for i in teams]
    if not scopes:
        return []
    team = team_sources(db,teams,issue=issue.id if issue else None,project=project.id if project else None)
    linked = ks.sources(db,projects)
    branch = db.query(*linked.c)
    if issue:
        branch = branch.filter(linked.c.kind=="issue",linked.c.source_id==str(issue.id))
    if document:
        branch = branch.filter(linked.c.kind=="document",linked.c.source_id==document.id)
    source = union_all(db.query(*team.c).statement,branch.statement).cte("agent_corpus")
    return ks.search(db, scopes, query[:400], corpus=source)["hits"]


def label(hit):
    name = hit["title"]
    if hit["page"]:
        unit = {"xlsx":"sheet","docx":"section","pdf":"p."}.get(name.lower().split(".")[-1],"section")
        name += f" {unit} {hit['page']}"
    return f"{hit['identifier']} · {name}" if hit["identifier"] else name
