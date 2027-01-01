"""Serialize filesystem publication across API and worker processes."""

import asyncio
import fcntl
import os
from contextlib import asynccontextmanager, suppress

from internal.common.leases import LeaseUnavailable, RedisLease
from internal.common.redis import get_redis_client


@asynccontextmanager
async def publication_lease(settings):
    lease = RedisLease(await get_redis_client(), "library:publication", ttl=120,
                       allow_local=settings.app_env in {"test", "development"})
    async with asyncio.timeout(120):
        while not await lease.acquire():
            await asyncio.sleep(0.2)
    try:
        async with lease.keepalive():
            settings.media_library_path.mkdir(parents=True, exist_ok=True)
            fd = os.open(settings.media_library_path / ".publication.lock", os.O_CREAT | os.O_RDWR, 0o600)
            try:
                # A stopped process cannot renew Redis. Keep its filesystem writes
                # exclusive until it resumes or exits, even after its TTL expires.
                spins = 0
                async with asyncio.timeout(120):
                    while True:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            spins += 1
                            if spins % 10 == 0:
                                await lease.assert_owned()
                            await asyncio.sleep(0.1)
                await lease.assert_owned()
                yield
                await lease.assert_owned()
            finally:
                os.close(fd)
    finally:
        with suppress(LeaseUnavailable):
            await lease.release()


async def publication_io(function, *args, **kwargs):
    """Run filesystem work off-loop without releasing its lease before it stops."""
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # A lease loss and process shutdown may cancel the owner repeatedly.
        # Keep the thread shielded until it has really stopped touching files.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
        raise
