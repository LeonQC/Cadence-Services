"""Receive, authenticate, and enqueue GitHub App webhook deliveries."""
import hashlib
import hmac
import json
import os
import re

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy.exc import IntegrityError

import github_models as gh
from database import SessionLocal

router = APIRouter(tags=["github"])
EVENTS = {"installation", "installation_repositories", "create", "push", "pull_request",
          "pull_request_review", "pull_request_review_comment", "check_run", "status"}
MAX_WEBHOOK = 25 * 1024 * 1024


@router.post("/github/webhook", status_code=202)
async def github_webhook(request: Request):
    secret = os.getenv("GITHUB_WEBHOOK_SECRET")
    signature = request.headers.get("x-hub-signature-256", "")
    if not secret or not re.fullmatch(r"sha256=[a-f0-9]{64}", signature):
        raise HTTPException(403, "Invalid webhook signature")
    digest = hmac.new(secret.encode(), digestmod=hashlib.sha256)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_WEBHOOK:
            raise HTTPException(413, "Webhook payload too large")
        digest.update(chunk)
        body.extend(chunk)
    if not hmac.compare_digest("sha256=" + digest.hexdigest(), signature):
        raise HTTPException(403, "Invalid webhook signature")

    event = request.headers.get("x-github-event")
    if event not in EVENTS:
        return {"accepted": True, "ignored": True}
    guid = request.headers.get("x-github-delivery", "")
    try:
        payload = json.loads(body)
        installation_id = payload["installation"]["id"]
        if not isinstance(installation_id, int) or isinstance(installation_id, bool):
            raise ValueError()
        if not re.fullmatch(r"[a-fA-F0-9-]{16,64}", guid):
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "Invalid GitHub delivery") from None

    with SessionLocal() as db:
        installation = db.get(gh.Installation, installation_id)
        if not installation or installation.status == "disconnected":
            return {"accepted": True, "ignored": True}
        if db.get(gh.Delivery, guid):
            return {"accepted": True, "duplicate": True}
        db.add(gh.Delivery(guid=guid, installation_id=installation_id,
                           workspace_id=installation.workspace_id, event=event, payload=payload))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            if not db.get(gh.Delivery, guid):
                raise
            return {"accepted": True, "duplicate": True}
    return {"accepted": True}
