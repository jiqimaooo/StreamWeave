from __future__ import annotations

import asyncio
import time
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy import select

from apps.api.deps import CurrentAdmin, DbSession, security
from internal.config.settings import get_settings
from internal.db.models import AdminUser, SystemSetting
from internal.monitoring import add_event
from internal.security.audit import record_audit_log
from internal.security.auth import (
    AuthError,
    create_access_token,
    hash_password,
    password_changed_setting_key,
    require_token_payload,
    revoke_token_jti,
    validate_new_password,
)
from internal.security.rate_limit import check_login_rate, verify_password_async

router = APIRouter(prefix="/auth", tags=["auth"])
# Precomputed valid bcrypt hash (cost 12) used when the username does not exist or is inactive
# so login responses have consistent timing and do not leak username existence.
_DUMMY_PASSWORD_HASH = "$2b$12$Utv9Eoa35KqCDDrLwxq.CuXfuAPMg1ipZrD5PUZYSaBim.n/hG.xO"


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=1024)


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    username: str


class MeResponse(BaseModel):
    username: str
    is_active: bool


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=1024)
    new_password: str = Field(min_length=8, max_length=1024)


@router.post("/login", response_model=LoginResponse)
async def login(body: LoginRequest, db: DbSession, request: Request):
    await check_login_rate(request.client.host if request.client else "unknown")
    result = await db.execute(select(AdminUser).where(AdminUser.username == body.username))
    user = result.scalar_one_or_none()
    await db.commit()
    password_hash = user.password_hash if user and user.password_hash else _DUMMY_PASSWORD_HASH
    password_ok = await verify_password_async(body.password, password_hash)
    if not user or not user.is_active or not password_ok:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")
    token = create_access_token(user.username)
    return LoginResponse(access_token=token, username=user.username)


@router.get("/me", response_model=MeResponse)
async def me(admin: CurrentAdmin):
    return MeResponse(username=admin.username, is_active=admin.is_active)


@router.post("/logout")
async def logout(
    db: DbSession,
    admin: CurrentAdmin,
    creds: Annotated[Optional[HTTPAuthorizationCredentials], Depends(security)],
):
    if creds and creds.credentials:
        try:
            payload = require_token_payload(creds.credentials)
            await revoke_token_jti(payload.get("jti"), payload.get("exp"))
        except AuthError:
            pass
    await record_audit_log(db, actor=admin.username, action="auth.logout")
    return {"ok": True}


@router.post("/change-password", response_model=LoginResponse)
async def change_password(
    body: ChangePasswordRequest,
    db: DbSession,
    admin: CurrentAdmin,
    creds: Annotated[Optional[HTTPAuthorizationCredentials], Depends(security)],
):
    if not await verify_password_async(body.current_password, admin.password_hash):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="当前密码不正确")
    if body.current_password == body.new_password:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="新密码不能与当前密码相同")
    settings = get_settings()
    try:
        validate_new_password(body.new_password, settings.app_env)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

    admin.password_hash = await asyncio.to_thread(hash_password, body.new_password)
    changed_ts = int(time.time())
    key = password_changed_setting_key(admin.username)
    row = await db.get(SystemSetting, key)
    if row is None:
        row = SystemSetting(key=key, is_secret=False)
        db.add(row)
    row.value = str(changed_ts)
    if creds and creds.credentials:
        try:
            payload = require_token_payload(creds.credentials)
            await revoke_token_jti(payload.get("jti"), payload.get("exp"))
        except AuthError:
            pass
    await record_audit_log(db, actor=admin.username, action="auth.password_changed")
    await add_event(
        db,
        level="warning",
        module="auth",
        event_type="auth.password_changed",
        message=f"管理员 {admin.username} 已修改登录密码，其他终端会话已失效",
    )
    await db.flush()
    new_token = create_access_token(admin.username, extra={"iat": changed_ts})
    return LoginResponse(access_token=new_token, username=admin.username)
