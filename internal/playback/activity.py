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
    acquired = False
    try:
        try:
            activity = ActivityLease(await lock.backend(), f"playback:active:{media_file_id}",
                                     allow_local=lock.allow_local)
            await activity.acquire()
            acquired = True
        finally:
            await lock.release(media_file_id)
        async with activity.keepalive():
            yield
    finally:
        if acquired and activity is not None:
            with suppress(LeaseUnavailable):
                await activity.release()
