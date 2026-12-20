"""Add GitHub workflow tables and import unambiguous legacy installations.

Run before deploying to an existing database, or let the API apply the same
additive migration on startup. Existing issues and GitHub commits are retained.
"""
from sqlalchemy import inspect, text

import github_models as gh
import models
from database import Base, engine
from sqlalchemy.orm import Session


def migrate():
    with engine.begin() as connection:
        if connection.dialect.name == "postgresql":
            connection.execute(text("SELECT pg_advisory_xact_lock(81247027)"))
        Base.metadata.create_all(bind=connection)
        if "github_installation_id" not in {column["name"] for column in inspect(connection).get_columns("integrations")}:
            connection.execute(text("ALTER TABLE integrations ADD COLUMN github_installation_id INTEGER"))
        if "due_date" not in {column["name"] for column in inspect(connection).get_columns("todos")}:
            connection.execute(text("ALTER TABLE todos ADD COLUMN due_date DATE"))
        with Session(bind=connection) as db:
            legacy = db.query(models.Integration).filter(
                models.Integration.provider == "github",
                models.Integration.github_installation_id.is_not(None)).all()
            counts = {}
            for link in legacy:
                counts[link.github_installation_id] = counts.get(link.github_installation_id, 0) + 1
            for link in legacy:
                install_id = link.github_installation_id
                if counts[install_id] != 1 or db.get(gh.Installation, install_id):
                    continue
                db.add(gh.Installation(id=install_id, workspace_id=link.workspace_id,
                                       status="active" if link.enabled else "disconnected",
                                       legacy_target=link.target))
            db.flush()


if __name__ == "__main__":
    migrate()
    print("GitHub workflow schema is up to date.")
