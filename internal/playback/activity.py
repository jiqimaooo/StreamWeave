"""Protect a bounded media read from concurrent replacement or cache deletion."""
from contextlib import asynccontextmanager, suppress

from internal.common.leases import ActivityLease, LeaseUnavailable
from internal.transfer.locks import TransferLock


@asynccontextmanager
async def media_read_activity(media_file_id, settings):
    lock = TransferLock(allow_local=settings.app_env in {"test", "development"})
    if not await lock.acquire(media_file_id):
        raise LeaseUnavailable("Media is busy; retry the health probe later")
    activity = None
    try:
        activity = ActivityLease(await lock.backend(), f"playback:active:{media_file_id}",
                                 allow_local=lock.allow_local)
        await activity.acquire()
    finally:
        await lock.release(media_file_id)
    try:
        async with activity.keepalive():
            yield
    finally:
        with suppress(LeaseUnavailable):
            await activity.release()
