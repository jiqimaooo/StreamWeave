"""Redis-backed transfer locks with in-memory fallback for tests."""

from __future__ import annotations

import time
from typing import Any

from internal.common.logging import get_logger

logger = get_logger(__name__)


class TransferLock:
    # Process-wide fallback locks (shared across TransferService instances)
    _shared_local: dict = {}

    def __init__(self, redis=None):
        self.redis = redis
        self._local = TransferLock._shared_local

    def _key(self, media_file_id: str) -> str:
        return f"transfer:{media_file_id}"

    async def acquire(self, media_file_id: str, ttl: int = 120) -> bool:
        key = self._key(media_file_id)
        if self.redis is not None:
            try:
                # SET NX EX
                ok = await self.redis.set(key, "1", nx=True, ex=ttl)
                return bool(ok)
            except Exception:  # noqa: BLE001
                logger.warning("Redis lock failed, using local lock")
        now = time.time()
        exp = self._local.get(key)
        if exp and exp > now:
            return False
        self._local[key] = now + ttl
        return True

    async def release(self, media_file_id: str) -> None:
        key = self._key(media_file_id)
        if self.redis is not None:
            try:
                await self.redis.delete(key)
            except Exception:  # noqa: BLE001
                pass
        self._local.pop(key, None)

    async def is_locked(self, media_file_id: str) -> bool:
        key = self._key(media_file_id)
        if self.redis is not None:
            try:
                return bool(await self.redis.exists(key))
            except Exception:  # noqa: BLE001
                pass
        exp = self._local.get(key)
        return bool(exp and exp > time.time())
