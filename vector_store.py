"""Private pgvector database. Only source pointers leave this service."""
import hmac
import json
import os
from functools import lru_cache

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field, FiniteFloat
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from psycopg import sql

router = APIRouter()


@lru_cache
def database():
    return create_engine(os.environ["CADENCE_VECTOR_DATABASE"], pool_pre_ping=True, hide_parameters=True,
                         connect_args={"connect_timeout":3, "options":"-c statement_timeout=10000"})


def initialize():
    with database().begin() as conn:
        conn.exec_driver_sql("""
          CREATE EXTENSION IF NOT EXISTS vector;
          CREATE TABLE IF NOT EXISTS refresh_jobs (
            project_id integer PRIMARY KEY, event_id uuid NOT NULL,
            attempts integer NOT NULL DEFAULT 0, due timestamptz NOT NULL DEFAULT now()
          );
          CREATE TABLE IF NOT EXISTS embeddings (
            project_id integer NOT NULL, model text NOT NULL, kind text NOT NULL,
            source_id text NOT NULL, page integer NOT NULL, revision text NOT NULL,
            chunk integer NOT NULL, embedding vector NOT NULL,
            PRIMARY KEY(project_id,model,kind,source_id,page,revision,chunk)
          )
        """)


        # Only the embedding worker has the owner connection. AI can read
        # vectors but cannot modify the corpus or inspect the pending jobs.
        password = os.environ["CADENCE_VECTOR_READER_PASSWORD"]
        if not conn.exec_driver_sql("SELECT 1 FROM pg_roles WHERE rolname='cadence_search'").first():
            with conn.connection.driver_connection.cursor() as cursor:
                cursor.execute(sql.SQL("CREATE ROLE cadence_search LOGIN PASSWORD {}").format(
                    sql.Literal(password)))
        conn.exec_driver_sql("GRANT SELECT ON embeddings TO cadence_search")


class Lookup(BaseModel):
    project_id: int | list[int]
    model: str = Field(max_length=200)
    embedding: list[FiniteFloat] = Field(min_length=1, max_length=16000)


@router.post("/internal/neighbors")
def neighbors(data: Lookup, authorization: str = Header(default="")):
    key = os.getenv("CADENCE_RAG_SECRET", "")
    if len(key) < 32 or not hmac.compare_digest(authorization.encode(), ("Bearer "+key).encode()):
        raise HTTPException(401, "Invalid service credential")
    try:
        with database().connect() as conn:
            rows = conn.execute(text("""
              WITH ranked AS (
                SELECT kind, source_id, page, revision, chunk,
                  CASE WHEN vector_dims(embedding)=:dims
                       THEN embedding <=> CAST(:query AS vector) END AS distance
                FROM embeddings WHERE project_id=ANY(:pid) AND model=:model
              ), best AS (
                SELECT DISTINCT ON(kind,source_id,page) * FROM ranked WHERE distance IS NOT NULL
                ORDER BY kind,source_id,page,distance,chunk
              )
              SELECT kind,source_id,page,revision,chunk FROM best
              ORDER BY distance,kind,source_id,page LIMIT 30
            """), dict(pid=data.project_id if isinstance(data.project_id,list) else [data.project_id], model=data.model, dims=len(data.embedding),
                       query=json.dumps(data.embedding)))
            return [dict(row) for row in rows.mappings()]
    except SQLAlchemyError:
        raise HTTPException(503, "Vector store unavailable") from None
