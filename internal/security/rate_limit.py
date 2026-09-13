"""Bound login work before password hashing, shared between API processes."""

import asyncio
import hashlib
import time
from collections import OrderedDict

from fastapi import HTTPException

from internal.common.redis import get_redis_client
from internal.config.settings import get_settings

_buckets: OrderedDict[str, tuple[int, float]] = OrderedDict()
_hash_slots = asyncio.Semaphore(4)
_COUNT = """local count = redis.call('INCR', KEYS[1])
if count == 1 then redis.call('EXPIRE', KEYS[1], 60) end
return {count, redis.call('TTL', KEYS[1])}"""


async def check_login_rate(peer: str) -> None:
    settings = get_settings()
    key = "auth:login:" + hashlib.sha256(peer.encode()).hexdigest()
    limit = settings.rate_limit_per_minute
    client = await get_redis_client()
    if client is not None:
        try:
            count, retry_after = await client.eval(_COUNT, 1, key)
        except Exception as exc:
            raise HTTPException(503, "Login temporarily unavailable") from exc
    else:
        if settings.app_env not in {"test", "development"}:
            raise HTTPException(503, "Login temporarily unavailable")
        now = time.monotonic()
        while _buckets and next(iter(_buckets.values()))[1] <= now:
            _buckets.popitem(last=False)
        count, expiry = _buckets.get(key, (0, now + 60))
        count += 1
        # Cap memory without evicting active limits for an attacker's new IPs.
        if key not in _buckets and len(_buckets) >= 4096:
            raise HTTPException(429, "Too many login attempts", headers={"Retry-After": "60"})
        _buckets[key] = (count, expiry)
        retry_after = max(1, int(expiry - now))
    if count > limit:
        raise HTTPException(429, "Too many login attempts", headers={"Retry-After": str(max(1, retry_after))})


async def verify_password_async(plain: str, hashed: str) -> bool:
    from internal.security.auth import verify_password
    async with _hash_slots:
        return await asyncio.to_thread(verify_password, plain, hashed)
