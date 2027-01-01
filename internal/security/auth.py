"""Authentication, password hashing, tokens, and credential encryption."""

from __future__ import annotations

import base64
import hashlib
import hmac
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
REFRESHED_TOKEN_HEADER = "X-Refreshed-Token"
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


def should_renew_access_token(payload: dict[str, Any], now: float | None = None) -> bool:
    """判断当前有效访问令牌是否需要滑动续期。

    规则：只要距离上次签发已过 renew_interval（或距到期不足新的总有效期减去续期间隔，
    例如旧版 24 小时令牌升级到 30 天后），就下发一枚延长满 30 天的新令牌。
    """
    settings = get_settings()
    total_ttl_seconds = max(60, int(settings.access_token_expire_minutes) * 60)
    renew_interval_seconds = min(
        max(0, int(settings.access_token_renew_interval_minutes) * 60),
        total_ttl_seconds // 2,
    )
    now_ts = time.time() if now is None else float(now)

    raw_exp = payload.get("exp")
    if raw_exp is not None:
        try:
            remaining = float(raw_exp) - now_ts
            # 若剩余寿命已低于“总有效期 - 续期间隔”，触发滑动续期
            if remaining <= total_ttl_seconds - renew_interval_seconds:
                return True
        except (TypeError, ValueError):
            pass

    raw_iat = payload.get("iat")
    if raw_iat is not None:
        try:
            if now_ts - float(raw_iat) >= renew_interval_seconds:
                return True
        except (TypeError, ValueError):
            pass

    return False


def renew_access_token(subject: str, payload: dict[str, Any]) -> str:
    """复用同一会话 jti 签发新的 30 天滑动令牌，兼顾并发请求稳定与登出统一吊销。"""
    now_ts = int(time.time())
    extra: dict[str, Any] = {}
    existing_jti = payload.get("jti")
    if isinstance(existing_jti, str) and existing_jti:
        extra["jti"] = existing_jti
    raw_iat = payload.get("iat")
    try:
        old_iat = int(float(raw_iat)) if raw_iat is not None else now_ts
    except (TypeError, ValueError):
        old_iat = now_ts
    extra["iat"] = max(now_ts, old_iat)
    return create_access_token(subject, extra=extra)


def _prune_local_revocations(now: float) -> None:
    expired = [jti for jti, exp in _LOCAL_REVOKED_JTIS.items() if exp <= now]
    for jti in expired:
        _LOCAL_REVOKED_JTIS.pop(jti, None)


async def revoke_token_jti(jti: str | None, exp: Any) -> None:
    if not jti:
        return
    now = time.time()
    settings = get_settings()
    min_sliding_ttl = max(60, int(settings.access_token_expire_minutes) * 60 + 60)
    try:
        exp_ts = float(exp)
    except (TypeError, ValueError):
        exp_ts = now + min_sliding_ttl
    # Sliding token renewal reuses the same jti, so revocation must cover the full sliding lifetime.
    ttl = max(min_sliding_ttl, int(exp_ts - now) + 60)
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
        leeway=5,
        options={"require": ["sub", "exp", "type"]},
    )


def create_scoped_play_token(
    media_file_id: str,
    *,
    play_token: str | None = None,
) -> str:
    """Derive a per-file HMAC play token so leaking one .strm cannot unlock other files or the master play_token."""
    secret = play_token if play_token is not None else get_settings().play_token
    digest = hmac.new(
        secret.encode("utf-8"),
        f"play:v1:{media_file_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return digest[:32]


def verify_play_token(
    token: str | None,
    *,
    media_file_id: str | None = None,
) -> bool:
    if not token:
        return False
    settings = get_settings()
    if secrets.compare_digest(token, settings.play_token):
        return True
    if media_file_id:
        expected = create_scoped_play_token(media_file_id, play_token=settings.play_token)
        if secrets.compare_digest(token, expected):
            return True
    return False


def create_mock_stream_signature(
    file_id: str,
    *,
    expires_in: int = 300,
    secret: str | None = None,
) -> tuple[int, str]:
    """Sign a short-lived query token for /api/v1/mock-quark/stream/{file_id}."""
    settings = get_settings()
    key = secret if secret is not None else f"{settings.secret_key}:{settings.play_token}"
    exp = int(time.time()) + max(10, int(expires_in))
    sig = hmac.new(
        key.encode("utf-8"),
        f"mock-stream:v1:{file_id}:{exp}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]
    return exp, sig


def verify_mock_stream_signature(
    file_id: str,
    exp: str | int | None,
    sig: str | None,
    *,
    secret: str | None = None,
) -> bool:
    if not file_id or exp is None or not sig:
        return False
    try:
        exp_ts = int(exp)
    except (TypeError, ValueError):
        return False
    if exp_ts < int(time.time()):
        return False
    settings = get_settings()
    key = secret if secret is not None else f"{settings.secret_key}:{settings.play_token}"
    expected = hmac.new(
        key.encode("utf-8"),
        f"mock-stream:v1:{file_id}:{exp_ts}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]
    return hmac.compare_digest(str(sig), expected)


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
