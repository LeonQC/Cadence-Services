"""Retry persisted GitHub deliveries without blocking webhook responses."""
import asyncio
import logging
from datetime import timedelta

import httpx
from sqlalchemy import exists, update
from sqlalchemy.orm import aliased

import github_models as gh
import models
from database import SessionLocal
from github_sync import handle_delivery

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 6
LEASE = timedelta(minutes=15)


def claim():
    with SessionLocal() as db:
        now = models.utcnow()
        active = aliased(gh.Delivery)
        installation_busy = exists().where(
            active.installation_id == gh.Delivery.installation_id,
            active.state == "processing", active.available_at > now)
        candidate = db.query(gh.Delivery).filter(
            gh.Delivery.state.in_(["queued", "processing"]),
            gh.Delivery.available_at <= now,
            ~installation_busy,
        ).order_by(gh.Delivery.received_at).first()
        if candidate is None:
            return None
        # Serialize the brief claim transaction per installation across workers.
        # Its processing lease remains visible after the transaction commits.
        installation = db.query(gh.Installation).filter_by(id=candidate.installation_id).with_for_update(skip_locked=True).first()
        if installation is None:
            return None
        if db.query(gh.Delivery).filter(
                gh.Delivery.installation_id == installation.id, gh.Delivery.state == "processing",
                gh.Delivery.available_at > now).first():
            return None
        attempt = candidate.attempts
        result = db.execute(update(gh.Delivery).where(
            gh.Delivery.guid == candidate.guid, gh.Delivery.attempts == attempt,
            gh.Delivery.state.in_(["queued", "processing"]), gh.Delivery.available_at <= now,
        ).values(attempts=attempt + 1, state="processing", available_at=now + LEASE)
          .execution_options(synchronize_session=False))
        if not result.rowcount:
            return None
        work = (candidate.guid, attempt + 1, candidate.event, candidate.workspace_id,
                candidate.installation_id, candidate.payload)
        db.commit()
        return work


async def process_next():
    work = claim()
    if work is None:
        return False
    guid, attempt, event, workspace_id, installation_id, payload = work
    now = models.utcnow()
    failure = None
    try:
        await asyncio.wait_for(handle_delivery(event, workspace_id, installation_id, payload),
                               timeout=LEASE.total_seconds() - 60)
    except Exception as exc:
        failure = type(exc).__name__
        if isinstance(exc, httpx.HTTPStatusError):
            failure = f"GitHub HTTP {exc.response.status_code}"
        log.warning("GitHub delivery %s failed (%s, attempt %d)", guid, failure, attempt)
    with SessionLocal() as db:
        row = db.get(gh.Delivery, guid)
        if not row or row.attempts != attempt or row.state != "processing":
            return True
        row.error = failure
        if failure and attempt < MAX_ATTEMPTS:
            row.state = "queued"
            row.available_at = now + timedelta(seconds=min(60 * 2 ** (attempt - 1), 1800))
        else:
            row.state = "failed" if failure else "processed"
            row.finished_at = models.utcnow()
            if not failure:
                row.payload = None
        db.commit()
    return True


async def serve():
    while True:
        try:
            if await process_next():
                continue
        except Exception:
            log.error("GitHub delivery worker could not access its queue")
        await asyncio.sleep(2)
