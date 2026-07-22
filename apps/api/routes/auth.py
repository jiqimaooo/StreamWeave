from __future__ import annotations

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from apps.api.deps import CurrentAdmin, DbSession
from internal.db.models import AdminUser
from internal.security.auth import create_access_token, verify_password

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str
    password: str = Field(min_length=1)


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    username: str


class MeResponse(BaseModel):
    username: str
    is_active: bool


@router.post("/login", response_model=LoginResponse)
async def login(body: LoginRequest, db: DbSession):
    result = await db.execute(select(AdminUser).where(AdminUser.username == body.username))
    user = result.scalar_one_or_none()
    if not user or not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")
    token = create_access_token(user.username)
    return LoginResponse(access_token=token, username=user.username)


@router.get("/me", response_model=MeResponse)
async def me(admin: CurrentAdmin):
    return MeResponse(username=admin.username, is_active=admin.is_active)
