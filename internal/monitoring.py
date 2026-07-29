"""Persistent task progress and structured system events."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.db.models import SystemEvent, TaskState


TASK_LABELS = {
    "catalog_supplement": "资源补库",
    "catalog_metadata": "元数据与剧集完整性校验",
    "catalog_cleanup": "全库孤儿清理",
    "search_index_prefetch": "搜索索引预抓取",
    "tmdb_sync": "热门影视同步",
}

DEPRECATED_TASK_KEYS = {
    "quark_share_expand",
    "emby_refresh",
    "catalog_target_sync",
}


async def ensure_task_states(session: AsyncSession) -> None:
    await session.execute(
        delete(TaskState).where(TaskState.key.in_(DEPRECATED_TASK_KEYS))
    )
    states = {
        state.key: state
        for state in (await session.execute(select(TaskState))).scalars().all()
    }
    for key, label in TASK_LABELS.items():
        if key not in states:
            session.add(TaskState(key=key, label=label))
        elif states[key].label != label:
            states[key].label = label
    await session.flush()


async def recover_interrupted_tasks(session: AsyncSession) -> int:
    """Mark work left running by a previous worker process as interrupted."""
    states = (
        await session.execute(select(TaskState).where(TaskState.status == "running"))
    ).scalars().all()
    finished_at = datetime.now(timezone.utc)
    for state in states:
        state.status = "failed"
        state.phase = "服务重启导致任务中断，等待下次运行"
        state.last_error = "worker restarted before the task completed"
        state.last_finished_at = finished_at
        state.run_requested = False
        state.retry_requested = False
    await session.flush()
    return len(states)


async def get_task_state(session: AsyncSession, key: str) -> TaskState:
    state = await session.get(TaskState, key)
    if state is None:
        state = TaskState(key=key, label=TASK_LABELS[key])
        session.add(state)
        await session.flush()
    return state


async def add_event(
    session: AsyncSession,
    *,
    level: str,
    module: str,
    event_type: str,
    message: str,
    task_key: str | None = None,
    detail: dict | str | None = None,
) -> None:
    payload = json.dumps(detail, ensure_ascii=False) if isinstance(detail, dict) else detail
    session.add(
        SystemEvent(
            level=level,
            module=module,
            event_type=event_type,
            task_key=task_key,
            message=message,
            detail=payload,
        )
    )
    await session.flush()


async def update_task_progress(
    session: AsyncSession,
    key: str,
    *,
    status: str | None = None,
    phase: str | None = None,
    completed: int | None = None,
    total: int | None = None,
    success_count: int | None = None,
    failure_count: int | None = None,
    duration_seconds: float | None = None,
    last_error: str | None = None,
    finished: bool = False,
    next_run_at: datetime | None = None,
) -> TaskState:
    state = await get_task_state(session, key)
    if status is not None:
        state.status = status
    if phase is not None:
        state.phase = phase
    if completed is not None:
        state.completed = completed
    if total is not None:
        state.total = total
    if success_count is not None:
        state.success_count = success_count
    if failure_count is not None:
        state.failure_count = failure_count
    if last_error is not None:
        state.last_error = last_error
    if next_run_at is not None:
        state.next_run_at = next_run_at
    if status == "running" and state.last_started_at is None:
        state.last_started_at = datetime.now(timezone.utc)
    if duration_seconds and completed:
        rate = int(completed * 3600 / max(duration_seconds, 0.001))
        samples = json.loads(state.rate_samples or "[]")[-4:] + [rate]
        state.rate_samples = json.dumps(samples)
        state.rate_per_hour = int(sum(samples) / len(samples))
        remaining = max(0, state.total - state.completed)
        state.eta_seconds = int(remaining * 3600 / state.rate_per_hour) if state.rate_per_hour else None
    if finished:
        state.last_finished_at = datetime.now(timezone.utc)
        state.run_requested = False
        state.retry_requested = False
    await session.flush()
    return state


async def prune_events(session: AsyncSession) -> None:
    now = datetime.now(timezone.utc)
    await session.execute(
        delete(SystemEvent).where(
            ((SystemEvent.level == "info") & (SystemEvent.created_at < now - timedelta(days=30)))
            | ((SystemEvent.level.in_(["warning", "error"])) & (SystemEvent.created_at < now - timedelta(days=90)))
        )
    )
