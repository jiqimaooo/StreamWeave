"""One bounded Redis connection pool per application event loop."""

from __future__ import annotations

import asyncio
from weakref import WeakKeyDictionary

from redis.asyncio import Redis

from internal.config.settings import get_settings

_clients: WeakKeyDictionary = WeakKeyDictionary()


async def get_redis_client() -> Redis | None:
    settings = get_settings()
    # Unit tests deliberately use local coordination unless they inject Redis.
    if settings.app_env == "test":
        return None
    loop = asyncio.get_running_loop()
    if loop not in _clients:
        _clients[loop] = Redis.from_url(
            settings.redis_url, decode_responses=True, max_connections=64,
            socket_connect_timeout=3, socket_timeout=5,
        )
    return _clients[loop]


async def close_redis_client() -> None:
    client = _clients.pop(asyncio.get_running_loop(), None)
    if client is not None:
        await client.aclose()
