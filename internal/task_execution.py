"""Owned task execution, renewal, and terminal outcome publication."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import time
from typing import Awaitable, Callable

from sqlalchemy import or_, select, update

from internal.common.leases import LeaseLost, RedisLease
from internal.common.logging import get_logger, redact_text
from internal.common.redis import get_redis_client
from internal.config.settings import get_settings
from internal.db.base import get_session_factory
from internal.db.models import TaskState
from internal.monitoring import add_event, ensure_task_states, update_task_progress

logger = get_logger(__name__)
TASK_LEASE_SECONDS = 120
TASK_HEARTBEAT_SECONDS = 10
current_task_owner: ContextVar[tuple[str, str] | None] = ContextVar("task_owner", default=None)


def result_status(result: dict) -> str:
    """Count failures independently from how much useful work was completed."""
    explicit = result.get("status")
    if explicit in {"success", "partial", "skipped", "failed", "interrupted"}:
        return explicit
    if result.get("skipped"):
        return "skipped"
    failed = int(result.get("failed") or 0)
    if failed:
        return "partial" if int(result.get("success") or 0) > 0 else "failed"
    return "success"


def result_error(result: dict, status: str) -> str | None:
    """Preserve bounded, redacted causes even when an operation only returns lists."""
    errors = []
    for key in ("error", "errors", "source_failures", "generation_error_details"):
        value = result.get(key)
        values = value if isinstance(value, list) else [value]
        errors.extend(str(item) for item in values if item)
    for key in ("refresh", "anime_library"):
        detail = result.get(key)
        if isinstance(detail, dict) and detail.get("ok") is False:
            errors.append(f"{key}: {detail.get('message') or detail.get('error') or '媒体服务刷新失败'}")
    if not errors and status in {"failed", "partial", "interrupted"}:
        errors.append(str(result.get("phase") or f"{int(result.get('failed') or 0)} 项处理失败，请查看本次任务事件"))
    return redact_text("；".join(dict.fromkeys(errors))[:4000]) if errors else None


async def _heartbeat(key: str, owner: str) -> None:
    factory = get_session_factory()
    while True:
        await asyncio.sleep(TASK_HEARTBEAT_SECONDS)
        now = datetime.now(timezone.utc)
        async with asyncio.timeout(max(15, TASK_HEARTBEAT_SECONDS)), factory() as session:
            result = await session.execute(
                update(TaskState).execution_options(synchronize_session=False).where(
                    TaskState.key == key, TaskState.run_owner == owner,
                    TaskState.status == "running",
                ).values(heartbeat_at=now, lease_expires_at=now + timedelta(seconds=TASK_LEASE_SECONDS))
            )
            if result.rowcount != 1:
                raise LeaseLost("Task ownership changed")
            await session.commit()


async def _with_heartbeat(key: str, owner: str, operation: Callable[[], Awaitable[dict]]) -> dict:
    work = asyncio.create_task(operation())
    heartbeat = asyncio.create_task(_heartbeat(key, owner))
    try:
        done, _ = await asyncio.wait({work, heartbeat}, return_when=asyncio.FIRST_COMPLETED)
        if heartbeat in done:
            try:
                await heartbeat
            except Exception as exc:
                raise LeaseLost("Task heartbeat could not verify ownership") from exc
            raise LeaseLost("Task heartbeat stopped")
        return await work
    finally:
        work.cancel()
        heartbeat.cancel()
        await asyncio.gather(work, heartbeat, return_exceptions=True)


async def execute_monitored(
    key: str,
    operation: Callable[[], Awaitable[dict]],
    *,
    running: set[str],
    handles: dict[str, asyncio.Task],
    allow_disabled: bool = False,
    request_only: bool = False,
) -> dict:
    # No await may precede this claim: concurrent coroutines share this set.
    if key in running:
        return {"status": "skipped", "skipped": True, "phase": "任务已在运行"}
    running.add(key)
    current = asyncio.current_task()
    if current is not None:
        handles[key] = current
    factory = get_session_factory()
    lease = None
    owner = None
    context_token = None
    started = time.monotonic()

    async def finish(result: dict) -> dict:
        status = result_status(result)
        async with factory() as session:
            state = (await session.execute(select(TaskState).where(
                TaskState.key == key, TaskState.run_owner == owner,
            ).with_for_update())).scalar_one_or_none()
            if state is None:
                return {"status": "interrupted", "phase": "任务所有权已失效"}
            if state.cancel_requested:
                status = "interrupted"
                result = {**result, "phase": "已停止"}
            phase = result.get("phase") or {
                "success": "已完成", "partial": "部分完成", "skipped": "已跳过",
                "failed": "运行失败", "interrupted": "任务已中断",
            }[status]
            result = {**result, "error": result_error(result, status)}
            duration = max(0.001, time.monotonic() - started)
            state = await update_task_progress(
                session, key, status=status, phase=str(phase),
                completed=int(result.get("completed", state.completed) or 0),
                total=int(result.get("total", state.total) or result.get("completed") or 0),
                success_count=int(result.get("success", state.success_count) or 0),
                failure_count=int(result.get("failed", state.failure_count) or 0),
                last_error=result.get("error"), duration_seconds=duration, finished=True,
            )
            state.run_owner = None
            state.lease_expires_at = None
            if key == "catalog_supplement" and state.rate_per_hour:
                state.eta_seconds = int(int(result.get("queue_remaining") or 0) * 3600 / state.rate_per_hour)
            await add_event(
                session, level="info" if status == "success" else "warning",
                module="worker", event_type=f"task.{status}", task_key=key,
                message=f"{state.label}：{phase}",
                detail={**result, "status": status, "duration_seconds": round(duration, 1)},
            )
            await session.commit()
        return {**result, "status": status}

    try:
        settings = get_settings()
        lease = RedisLease(
            await get_redis_client(), f"task:{key}", ttl=TASK_LEASE_SECONDS,
            allow_local=settings.app_env.strip().lower() in {"development", "test"},
        )
        if not await lease.acquire():
            return {"status": "skipped", "skipped": True, "phase": "任务已由其他 Worker 领取"}
        now = datetime.now(timezone.utc)
        async with factory() as session:
            await ensure_task_states(session)
            criteria = [
                TaskState.key == key,
                or_(TaskState.run_owner.is_(None), TaskState.lease_expires_at <= now),
            ]
            if not allow_disabled:
                criteria.append(TaskState.paused.is_(False))
            if request_only:
                criteria.extend([TaskState.run_requested.is_(True), TaskState.cancel_requested.is_(False)])
            claimed = await session.execute(update(TaskState).execution_options(synchronize_session=False).where(*criteria).values(
                run_owner=lease.token, heartbeat_at=now,
                lease_expires_at=now + timedelta(seconds=TASK_LEASE_SECONDS),
                status="running", phase="正在启动", completed=0, total=0,
                success_count=0, failure_count=0, last_started_at=now,
                last_error=None, run_requested=False, retry_requested=False,
                cancel_requested=False,
            ))
            await session.commit()
            if claimed.rowcount != 1:
                return {"status": "skipped", "skipped": True, "phase": "任务已暂停或正在运行"}
        # Only a committed database claim may publish a terminal outcome.
        owner = lease.token
        context_token = current_task_owner.set((key, owner))
        async with lease.keepalive():
            result = await _with_heartbeat(key, owner, operation)
            await lease.assert_owned()
            return await finish(result)
    except asyncio.CancelledError:
        if owner:
            # Protect final DB status write from repeated control_loop cancellations.
            done_task = asyncio.create_task(
                finish({"status": "interrupted", "phase": "已停止", "error": "任务被停止或 Worker 正在退出"})
            )
            while not done_task.done():
                try:
                    await asyncio.shield(done_task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
        raise
    except LeaseLost as exc:
        if owner:
            await finish({"status": "interrupted", "phase": "所有权失效，任务已中断",
                          "error": f"{exc}；请检查 Worker 心跳、数据库和 Redis 连接"})
        return {"status": "interrupted", "phase": "所有权失效，任务已中断"}
    except Exception as exc:
        logger.exception("task execution failed key=%s", key)
        if owner:
            return await finish({"failed": 1, "error": redact_text(str(exc))})
        # A failed claim must not consume a scheduled/manual run or override a paused task.
        async with factory() as session:
            criteria = [TaskState.key == key, TaskState.run_owner.is_(None)]
            if request_only:
                criteria.append(TaskState.run_requested.is_(True))
            elif not allow_disabled:
                criteria.append(TaskState.paused.is_(False))
            await session.execute(update(TaskState).execution_options(synchronize_session=False).where(*criteria).values(run_requested=True, phase="执行依赖不可用，等待重试", last_error=redact_text(str(exc))))
            await session.commit()
        return {"status": "skipped", "skipped": True, "phase": "执行依赖不可用，等待重试"}
    finally:
        if context_token is not None:
            current_task_owner.reset(context_token)
        try:
            if lease is not None:
                try:
                    await lease.release()
                except Exception:  # noqa: BLE001
                    logger.warning("Failed to release task lease key=%s", key)
        finally:
            running.discard(key)
            if handles.get(key) is current:
                handles.pop(key, None)
