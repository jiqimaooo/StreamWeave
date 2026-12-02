"""FastAPI dependencies."""

from __future__ import annotations

from typing import Annotated, Optional

from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.config.settings import Settings
from internal.config.runtime import get_effective_settings
from internal.common.redis import get_redis_client
from internal.db.base import get_db
from internal.db.models import AdminUser, SystemSetting
from internal.security.auth import (
    AuthError,
    REFRESHED_TOKEN_HEADER,
    is_token_jti_revoked,
    password_changed_setting_key,
    renew_access_token,
    require_token_payload,
    should_renew_access_token,
)

security = HTTPBearer(auto_error=False)

DbSession = Annotated[AsyncSession, Depends(get_db)]

async def get_app_settings(db: DbSession) -> Settings:
    return await get_effective_settings(db)


AppSettings = Annotated[Settings, Depends(get_app_settings)]


async def get_redis():
    return await get_redis_client()


_NO_RENEW_PATHS = ("/api/v1/auth/logout", "/api/v1/auth/change-password")


async def get_current_admin(
    request: Request,
    response: Response,
    db: DbSession,
    creds: Annotated[Optional[HTTPAuthorizationCredentials], Depends(security)],
) -> AdminUser:
    if creds is None or not creds.credentials:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    try:
        payload = require_token_payload(creds.credentials)
    except AuthError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    if await is_token_jti_revoked(payload.get("jti")):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token has been revoked")
    username = payload.get("sub")
    result = await db.execute(select(AdminUser).where(AdminUser.username == username))
    user = result.scalar_one_or_none()
    if not user or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User inactive")
    changed_row = await db.get(SystemSetting, password_changed_setting_key(user.username))
    if changed_row and changed_row.value:
        try:
            changed_at = float(changed_row.value)
            token_iat = payload.get("iat")
            if token_iat is None or float(token_iat) < changed_at:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Password changed; please log in again",
                )
        except ValueError:
            pass
    if request.url.path not in _NO_RENEW_PATHS and should_renew_access_token(payload):
        response.headers[REFRESHED_TOKEN_HEADER] = renew_access_token(user.username, payload)
        if "cache-control" not in response.headers:
            response.headers["Cache-Control"] = "no-store"
    return user


CurrentAdmin = Annotated[AdminUser, Depends(get_current_admin)]
