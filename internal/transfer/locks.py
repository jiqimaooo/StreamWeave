"""Renewable ownership locks shared by transfers, playback starts and cache deletion."""
from __future__ import annotations

from contextlib import asynccontextmanager

from internal.common.leases import RedisLease
from internal.config.settings import get_settings


class TransferLock:
    def __init__(self, redis=None, *, allow_local: bool | None = None):
        self.redis = redis
        self.allow_local = (
            get_settings().app_env in {"development", "test"}
            if allow_local is None else allow_local
        )
        self._leases: dict[str, RedisLease] = {}

    async def backend(self):
        if self.redis is None and not self.allow_local:
            from internal.common.redis import get_redis_client
            self.redis = await get_redis_client()
        return self.redis

    async def acquire(self, media_file_id: str, ttl: float = 120) -> bool:
        lease = RedisLease(await self.backend(), f"transfer:{media_file_id}", ttl=ttl,
                           allow_local=self.allow_local)
        if await lease.acquire():
            self._leases[media_file_id] = lease
            return True
        return False

    async def release(self, media_file_id: str) -> None:
        lease = self._leases.pop(media_file_id, None)
        if lease:
            await lease.release()

    async def is_locked(self, media_file_id: str) -> bool:
        return await RedisLease(await self.backend(), f"transfer:{media_file_id}",
                                allow_local=self.allow_local).is_locked()

    async def assert_owned(self, media_file_id: str) -> None:
        await self._leases[media_file_id].assert_owned()

    @asynccontextmanager
    async def keepalive(self, media_file_id: str):
        async with self._leases[media_file_id].keepalive():
            yield
