"""Cross-process claims and cancellation for read-only directed searches."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable

from sqlalchemy import or_, select, update

from internal.common.leases import LeaseLost, RedisLease
from internal.common.redis import get_redis_client
from internal.config.settings import Settings
from internal.db.base import get_session_factory
from internal.db.models import DirectedSearchJob, DirectedSearchJobStatus

search_owner: ContextVar[str | None] = ContextVar("directed_search_owner", default=None)
LEASE_SECONDS = 120


async def commit_search(session, job: DirectedSearchJob) -> None:
    """Lock/check the persisted owner before flushing pending result/status writes."""
    owner = search_owner.get()
    with session.no_autoflush:
        state = (await session.execute(select(
            DirectedSearchJob.run_owner, DirectedSearchJob.status,
        ).where(DirectedSearchJob.id == job.id).with_for_update())).one_or_none()
    if state is None or state[0] != owner or state[1] != DirectedSearchJobStatus.running:
        await session.rollback()
        raise asyncio.CancelledError
    await session.commit()


async def recover_directed_searches(session) -> int:
    now = datetime.now(timezone.utc)
    result = await session.execute(update(DirectedSearchJob).execution_options(synchronize_session=False).where(
        DirectedSearchJob.status == DirectedSearchJobStatus.running,
        or_(DirectedSearchJob.run_owner.is_(None), DirectedSearchJob.lease_expires_at.is_(None),
            DirectedSearchJob.lease_expires_at <= now),
    ).values(status=DirectedSearchJobStatus.interrupted, phase="搜索中断，请重新搜索",
             error="Worker 未能续约，搜索已中断", run_owner=None, lease_expires_at=None))
    return result.rowcount


async def _watch_search(job_id: str, owner: str) -> None:
    factory = get_session_factory()
    last_renewed = datetime.now(timezone.utc)
    while True:
        await asyncio.sleep(0.5)
        async with factory() as session:
            row = (await session.execute(select(
                DirectedSearchJob.status, DirectedSearchJob.run_owner,
            ).where(DirectedSearchJob.id == job_id))).one_or_none()
            if row is None or row[1] != owner:
                raise LeaseLost("Directed search ownership changed")
            if row[0] in {DirectedSearchJobStatus.cancelled, DirectedSearchJobStatus.expired}:
                raise asyncio.CancelledError
            now = datetime.now(timezone.utc)
            if (now - last_renewed).total_seconds() >= 10:
                await session.execute(update(DirectedSearchJob).execution_options(synchronize_session=False).where(
                    DirectedSearchJob.id == job_id, DirectedSearchJob.run_owner == owner,
                ).values(heartbeat_at=now, lease_expires_at=now + timedelta(seconds=LEASE_SECONDS)))
                await session.commit()
                last_renewed = now


async def execute_search(job_id: str, settings: Settings, operation: Callable[[], Awaitable[None]]) -> None:
    lease = RedisLease(await get_redis_client(), f"directed-search:{job_id}", ttl=LEASE_SECONDS,
                       allow_local=settings.app_env.strip().lower() in {"test", "development"})
    if not await lease.acquire():
        return
    factory = get_session_factory()
    token = None
    claimed = False
    work = watcher = None
    try:
        now = datetime.now(timezone.utc)
        async with factory() as session:
            result = await session.execute(update(DirectedSearchJob).execution_options(synchronize_session=False).where(
                DirectedSearchJob.id == job_id,
                DirectedSearchJob.status == DirectedSearchJobStatus.queued,
                DirectedSearchJob.expires_at > now,
            ).values(status=DirectedSearchJobStatus.running, phase="正在解析媒体信息",
                     run_owner=lease.token, heartbeat_at=now,
                     lease_expires_at=now + timedelta(seconds=LEASE_SECONDS)))
            await session.commit()
            claimed = result.rowcount == 1
        if not claimed:
            return
        token = search_owner.set(lease.token)
        async with lease.keepalive():
            work = asyncio.create_task(operation())
            watcher = asyncio.create_task(_watch_search(job_id, lease.token))
            done, _ = await asyncio.wait({work, watcher}, timeout=180, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                raise TimeoutError("搜索超过 3 分钟，已安全停止")
            if watcher in done:
                await watcher
            await work
            await lease.assert_owned()
    except asyncio.CancelledError:
        for task in (work, watcher):
            if task is not None:
                task.cancel()
        await asyncio.gather(*(task for task in (work, watcher) if task is not None), return_exceptions=True)
        async with factory() as session:
            await session.execute(update(DirectedSearchJob).execution_options(synchronize_session=False).where(
                DirectedSearchJob.id == job_id, DirectedSearchJob.run_owner == lease.token,
                DirectedSearchJob.status == DirectedSearchJobStatus.running,
            ).values(status=DirectedSearchJobStatus.interrupted, phase="搜索中断，请重新搜索"))
            await session.commit()
        if asyncio.current_task().cancelling():
            raise
        return
    except Exception as exc:
        for task in (work, watcher):
            if task is not None:
                task.cancel()
        await asyncio.gather(*(task for task in (work, watcher) if task is not None), return_exceptions=True)
        async with factory() as session:
            await session.execute(update(DirectedSearchJob).execution_options(synchronize_session=False).where(
                DirectedSearchJob.id == job_id, DirectedSearchJob.run_owner == lease.token,
                DirectedSearchJob.status == DirectedSearchJobStatus.running,
            ).values(
                status=DirectedSearchJobStatus.interrupted if isinstance(exc, LeaseLost) else DirectedSearchJobStatus.failed,
                phase="搜索中断" if isinstance(exc, LeaseLost) else "搜索失败",
                error="搜索超过 3 分钟，已安全停止" if isinstance(exc, TimeoutError) else "搜索执行失败，请查看脱敏日志后重试",
            ))
            await session.commit()
        raise
    finally:
        for task in (work, watcher):
            if task is not None:
                task.cancel()
        await asyncio.gather(*(task for task in (work, watcher) if task is not None), return_exceptions=True)
        if claimed:
            async with factory() as session:
                await session.execute(update(DirectedSearchJob).execution_options(synchronize_session=False).where(
                    DirectedSearchJob.id == job_id, DirectedSearchJob.run_owner == lease.token,
                ).values(run_owner=None, lease_expires_at=None))
                await session.commit()
        if token is not None:
            search_owner.reset(token)
        await lease.release()
