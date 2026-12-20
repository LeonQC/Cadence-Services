"""Identity operations for the dedicated Auth database."""
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

import deps
import models
from routers import auth

router = APIRouter()


class Profile(BaseModel):
    first_name: str = Field(min_length=1, max_length=80)
    last_name: str = Field(default="", max_length=80)
    email: str | None = None


class Password(BaseModel):
    current_password: str = ""
    new_password: str = Field(min_length=8)
    confirm_password: str = Field(min_length=8)


@router.get("/internal/profile")
def profile(user=Depends(deps.require_user)):
    return dict(id=user.id, username=user.username, first_name=user.first_name,
                last_name=user.last_name, email=user.email,
                has_password=bool(user.hashed_password), google_connected=bool(user.google_sub),
                google_enabled=auth.google_login_enabled())


@router.patch("/api/settings/profile")
def update(payload: Profile, user=Depends(deps.require_user), db=Depends(deps.get_db)):
    user.first_name = payload.first_name.strip()
    user.last_name = payload.last_name.strip()
    if payload.email is not None:
        user.email = payload.email.strip() or None
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Email already in use") from None
    return dict(id=user.id, username=user.username, email=user.email, name=user.display_name)


@router.post("/api/settings/security/password")
def password(payload: Password, user=Depends(deps.require_user), db=Depends(deps.get_db)):
    if user.hashed_password and not auth.verify_password(payload.current_password, user.hashed_password):
        raise HTTPException(422, "Current password is incorrect")
    if payload.new_password != payload.confirm_password:
        raise HTTPException(422, "Passwords do not match")
    user.hashed_password = auth.get_password_hash(payload.new_password)
    db.commit()
    return {"message": "Password updated"}


@router.delete("/api/settings/accounts/google", status_code=204)
def disconnect(user=Depends(deps.require_user), db=Depends(deps.get_db)):
    if not user.hashed_password:
        raise HTTPException(422, "Set a password before disconnecting Google")
    user.google_sub = None
    db.query(models.OAuthToken).filter_by(user_id=user.id, provider="google").delete()
    db.commit()
    return Response(status_code=204)
