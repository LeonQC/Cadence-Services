"""Core-owned change notifications and private, current indexing snapshots."""
import hmac
import os
from fastapi import APIRouter, Header, HTTPException
from sqlalchemy import text

from database import engine, SessionLocal
from knowledge_search import sources, revision

router = APIRouter()
TOPIC = "cadence.retrieval.refresh.v1"


def install():
    # Coalesce changes per project. Replacing the event ID protects an in-flight
    # publication from acknowledging a later concurrent edit.
    with engine.begin() as conn:
        conn.exec_driver_sql("""
          CREATE TABLE IF NOT EXISTS retrieval_outbox (
            project_id integer PRIMARY KEY, event_id uuid NOT NULL DEFAULT gen_random_uuid(),
            queued_at timestamptz NOT NULL DEFAULT now()
          );
          CREATE OR REPLACE FUNCTION enqueue_retrieval() RETURNS trigger LANGUAGE plpgsql AS $$
          DECLARE prev integer; curr integer; prev_team integer; curr_team integer;
          BEGIN
            IF TG_TABLE_NAME='issue_comments' THEN
              IF TG_OP <> 'INSERT' THEN SELECT -team_id INTO prev_team FROM todos WHERE id=OLD.issue_id; END IF;
              IF TG_OP <> 'DELETE' THEN SELECT -team_id INTO curr_team FROM todos WHERE id=NEW.issue_id; END IF;
            ELSIF TG_TABLE_NAME='comment_pages' THEN
              SELECT -t.team_id INTO curr_team FROM todos t JOIN issue_comments c ON c.issue_id=t.id
              JOIN comment_files f ON f.comment_id=c.id WHERE f.id=NEW.file_id;
            ELSIF TG_TABLE_NAME='projects' THEN
              IF TG_OP <> 'INSERT' THEN prev := OLD.id; END IF;
              IF TG_OP <> 'DELETE' THEN curr := NEW.id; END IF;
            ELSE
              IF TG_OP <> 'INSERT' THEN prev := OLD.project_id; END IF;
              IF TG_OP <> 'DELETE' THEN curr := NEW.project_id; END IF;
            END IF;
            IF TG_TABLE_NAME='todos' THEN
              IF TG_OP <> 'INSERT' THEN prev_team := -OLD.team_id; END IF;
              IF TG_OP <> 'DELETE' THEN curr_team := -NEW.team_id; END IF;
            END IF;
            INSERT INTO retrieval_outbox(project_id)
              SELECT DISTINCT x FROM unnest(ARRAY[prev,curr,prev_team,curr_team]) AS x WHERE x IS NOT NULL ORDER BY x
              ON CONFLICT(project_id) DO UPDATE SET event_id=gen_random_uuid();
            RETURN NULL;
          END $$;
        """)
        for table in ("todos", "projects", "project_documents", "issue_comments", "comment_pages"):
            conn.exec_driver_sql(f"""
              CREATE OR REPLACE TRIGGER refresh_retrieval
              AFTER INSERT OR UPDATE OR DELETE ON {table}
              FOR EACH ROW EXECUTE FUNCTION enqueue_retrieval()
            """)
        conn.exec_driver_sql("""
          INSERT INTO retrieval_outbox(project_id) SELECT id FROM projects UNION ALL SELECT -id FROM teams
          ON CONFLICT(project_id) DO NOTHING
        """)


def publish(send):
    with engine.begin() as conn:
        rows = conn.execute(text("""
          SELECT project_id,event_id FROM retrieval_outbox ORDER BY queued_at LIMIT 20
        """)).all()
    for pid, eid in rows:
        send(str(pid), {"project_id":pid, "event_id":str(eid)})
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM retrieval_outbox WHERE project_id=:p AND event_id=:e"),
                         {"p":pid, "e":eid})
    return len(rows)


@router.get("/internal/retrieval/{project_id}")
def snapshot(project_id: int, authorization: str = Header(default="")):
    secret = os.environ.get("CADENCE_INDEX_KEY", "")
    if len(secret) < 32 or not hmac.compare_digest(authorization.encode(), ("Bearer "+secret).encode()):
        raise HTTPException(401, "Invalid worker credential")
    with SessionLocal() as db:
        if project_id < 0:
            from agent_corpus import team_sources
            source = team_sources(db, [-project_id])
        else:
            source = sources(db, project_id)
        rows = db.query(*source.c, revision(source).label("revision")).all()
        return [dict(row._mapping) for row in rows]
