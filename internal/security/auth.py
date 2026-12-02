"""Authentication, password hashing, tokens, and credential encryption."""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from cryptography.fernet import Fernet
import jwt
from jwt import InvalidTokenError
from passlib.context import CryptContext

from internal.common.redis import get_redis_client
from internal.config.settings import get_settings

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
ALGORITHM = "HS256"
_LOCAL_REVOKED_JTIS: dict[str, float] = {}
_PASSWORD_CHANGED_KEY_PREFIX = "auth_password_changed_at:"


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)


def password_changed_setting_key(username: str) -> str:
    return f"{_PASSWORD_CHANGED_KEY_PREFIX}{username}"


def validate_new_password(password: str, app_env: str = "production") -> None:
    cleaned = password.strip()
    min_len = 8 if app_env.strip().lower() in {"development", "test"} else 12
    if len(cleaned) < min_len:
        raise ValueError(f"新密码长度至少为 {min_len} 位")
    lowered = cleaned.lower()
    if any(marker in lowered for marker in ("change-me", "change_me", "changeme", "admin123")):
        raise ValueError("新密码过于简单，请避免常见默认口令")


def create_access_token(subject: str, extra: dict[str, Any] | None = None) -> str:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    expire = now + timedelta(minutes=settings.access_token_expire_minutes)
    payload: dict[str, Any] = {
        "sub": subject,
        "exp": expire,
        "iat": int(now.timestamp()),
        "jti": secrets.token_urlsafe(16),
        "type": "access",
    }
    if extra:
        payload.update(extra)
    return jwt.encode(payload, settings.secret_key, algorithm=ALGORITHM)


def _prune_local_revocations(now: float) -> None:
    expired = [jti for jti, exp in _LOCAL_REVOKED_JTIS.items() if exp <= now]
    for jti in expired:
        _LOCAL_REVOKED_JTIS.pop(jti, None)


async def revoke_token_jti(jti: str | None, exp: Any) -> None:
    if not jti:
        return
    now = time.time()
    try:
        exp_ts = float(exp)
    except (TypeError, ValueError):
        exp_ts = now + 86400
    ttl = max(60, int(exp_ts - now) + 60)
    client = await get_redis_client()
    if client is not None:
        try:
            await client.set(f"auth:revoked:{jti}", "1", ex=ttl)
            return
        except Exception:  # noqa: BLE001
            pass
    _prune_local_revocations(now)
    _LOCAL_REVOKED_JTIS[jti] = now + ttl


async def is_token_jti_revoked(jti: str | None) -> bool:
    if not jti:
        return False
    client = await get_redis_client()
    if client is not None:
        try:
            if await client.exists(f"auth:revoked:{jti}"):
                return True
        except Exception:  # noqa: BLE001
            pass
    now = time.time()
    _prune_local_revocations(now)
    return _LOCAL_REVOKED_JTIS.get(jti, 0) > now


def decode_access_token(token: str) -> dict[str, Any]:
    settings = get_settings()
    return jwt.decode(
        token,
        settings.secret_key,
        algorithms=[ALGORITHM],
        options={"require": ["sub", "exp", "type"]},
    )


def verify_play_token(token: str | None) -> bool:
    if not token:
        return False
    settings = get_settings()
    return secrets.compare_digest(token, settings.play_token)


def _fernet() -> Fernet:
    settings = get_settings()
    # Derive a stable 32-byte key from encryption_key
    digest = hashlib.sha256(settings.encryption_key.encode("utf-8")).digest()
    key = base64.urlsafe_b64encode(digest)
    return Fernet(key)


def encrypt_secret(value: str) -> str:
    if not value:
        return ""
    return _fernet().encrypt(value.encode("utf-8")).decode("utf-8")


def decrypt_secret(value: str) -> str:
    if not value:
        return ""
    return _fernet().decrypt(value.encode("utf-8")).decode("utf-8")


class AuthError(Exception):
    pass


def require_token_payload(token: str) -> dict[str, Any]:
    try:
        payload = decode_access_token(token)
        if payload.get("type") != "access":
            raise AuthError("Invalid token type")
        return payload
    except InvalidTokenError as exc:
        raise AuthError("Invalid or expired token") from exc
