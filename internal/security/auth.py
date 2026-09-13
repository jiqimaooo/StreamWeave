"""Authentication, password hashing, tokens, and credential encryption."""

from __future__ import annotations

import base64
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from cryptography.fernet import Fernet
import jwt
from jwt import InvalidTokenError
from passlib.context import CryptContext

from internal.config.settings import get_settings

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
ALGORITHM = "HS256"


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)


def create_access_token(subject: str, extra: dict[str, Any] | None = None) -> str:
    settings = get_settings()
    expire = datetime.now(timezone.utc) + timedelta(
        minutes=settings.access_token_expire_minutes
    )
    payload: dict[str, Any] = {"sub": subject, "exp": expire, "type": "access"}
    if extra:
        payload.update(extra)
    return jwt.encode(payload, settings.secret_key, algorithm=ALGORITHM)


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
