"""Serialize catalog mutations across API, workers, and directed applications."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from weakref import WeakKeyDictionary

from sqlalchemy import event
from sqlalchemy.orm import Session

from internal.common.leases import LeaseUnavailable, RedisLease
from internal.common.redis import get_redis_client
from internal.config.settings import get_settings

_locks: WeakKeyDictionary = WeakKeyDictionary()
_owner: ContextVar[tuple | None] = ContextVar("catalog_write_owner", default=None)
_PENDING_WRITES = "catalog_pending_writes"


@event.listens_for(Session, "after_flush")
def _record_flushed_writes(session, _flush_context):
    # Flushed objects disappear from new/dirty/deleted before they are committed.
    session.info[_PENDING_WRITES] = True


@event.listens_for(Session, "do_orm_execute")
def _record_executed_writes(execution):
    # This also covers Core DML issued through Session.execute. Treat opaque SQL
    # conservatively: only a known SELECT may be committed as a dependency read.
    if not execution.is_select:
        execution.session.info[_PENDING_WRITES] = True


@event.listens_for(Session, "after_transaction_end")
def _clear_pending_writes(session, transaction):
    if transaction.parent is None:
        session.info.pop(_PENDING_WRITES, None)


def _local_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    if loop not in _locks:
        _locks[loop] = asyncio.Lock()
    return _locks[loop]


@asynccontextmanager
async def catalog_write():
    current = asyncio.current_task()
    existing = _owner.get()
    if existing is not None and existing[0] is current:
        await existing[1].assert_owned()
        yield existing[1]
        return
    async with _local_lock():
        settings = get_settings()
        lease = RedisLease(await get_redis_client(), "catalog:write", ttl=120,
                           allow_local=settings.app_env in {"test", "development"})
        token = None
        try:
            while not await lease.acquire():
                await asyncio.sleep(0.5)
            token = _owner.set((current, lease))
            async with lease.keepalive():
                yield lease
                await lease.assert_owned()
        finally:
            if token is not None:
                _owner.reset(token)
            with suppress(LeaseUnavailable):
                await lease.release()


@asynccontextmanager
async def catalog_transaction(session):
    """Commit a root catalog operation; nested writers leave its transaction alone.

    An existing catalog_write owner keeps responsibility for explicit commits or
    rollbacks. A root operation accepts dependency reads, but catalog mutations
    must begin inside the context (including writes already flushed to the DB).
    """
    existing = _owner.get()
    if existing is not None and existing[0] is asyncio.current_task():
        await existing[1].assert_owned()
        yield
        await existing[1].assert_owned()
        return
    if (session.new or session.dirty or session.deleted or
            session.info.get(_PENDING_WRITES)):
        raise RuntimeError("Enter catalog_write before mutating catalog records")
    # Dependency reads must not hold a transaction while waiting for another writer.
    # Only known reads reach here; commit preserves loaded ORM attributes, unlike
    # rollback, which expires them even with expire_on_commit=False.
    if session.in_transaction():
        await session.commit()
    async with catalog_write() as lease:
        try:
            yield
            await lease.assert_owned()
            await session.commit()
        except BaseException:
            await session.rollback()
            raise


class CatalogWorkLock:
    """Compatibility surface for worker operations using an async lock."""

    def __init__(self):
        self._entries: ContextVar[tuple] = ContextVar("catalog_lock_entries", default=())

    def locked(self) -> bool:
        return _local_lock().locked()

    async def __aenter__(self):
        context = catalog_write()
        await context.__aenter__()
        self._entries.set((*self._entries.get(), context))
        return self

    async def __aexit__(self, *exc):
        entries = self._entries.get()
        self._entries.set(entries[:-1])
        return await entries[-1].__aexit__(*exc)
