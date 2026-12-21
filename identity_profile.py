"""Resolve a verified browser identity without reading the Auth database."""
import os

import httpx
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

import models
import provisioning


async def resolve(db, raw, uid):
    headers = {"authorization": "Bearer " + raw,
               "x-cadence-profile": os.environ["CADENCE_PROFILE_KEY"]}
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
            result = await client.get("http://auth:8201/internal/profile", headers=headers)
        if result.status_code == 401:
            return None
        result.raise_for_status()
        profile = result.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, "Identity service unavailable") from None
    if profile["id"] != uid:
        return None

    fields = ("username", "email", "first_name", "last_name")
    user = db.get(models.Users, uid)
    if not user or any(getattr(user, k) != profile[k] for k in fields):
        try:
            # Serialize simultaneous first requests from the SPA.
            db.execute(text("SELECT pg_advisory_xact_lock(81247028)"))
            user = db.get(models.Users, uid, populate_existing=True)
            if user is None:
                user = models.Users(id=uid, is_active=True, **{k: profile[k] for k in fields})
                db.add(user)
                db.flush()
                provisioning.provision_personal_workspace(db, user)
            else:
                for k in fields:
                    setattr(user, k, profile[k])
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "Profile conflicts with an existing account") from None
    if not user.is_active:
        return None
    db.info["identity"] = profile
    return user
