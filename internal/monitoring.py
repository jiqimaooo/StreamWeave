"""Persistent task progress and structured system events."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.db.models import SystemEvent, TaskState


TASK_TIMEZONE_NAME = "Asia/Shanghai"
TASK_TIMEZONE = ZoneInfo(TASK_TIMEZONE_NAME)


@dataclass(frozen=True)
class TaskDefinition:
    key: str
    label: str
    description: str
    schedule_type: Literal["daily", "interval"]
    default_schedule_time: str | None = None
    default_interval_minutes: int | None = None


TASK_DEFINITIONS = {
    definition.key: definition
    for definition in (
        TaskDefinition(
            key="catalog_supplement",
            label="资源补库",
            description="为待处理影视定向搜索可用资源，入库后刷新媒体库。",
            schedule_type="interval",
            default_interval_minutes=60,
        ),
        TaskDefinition(
            key="catalog_metadata",
            label="元数据与剧集完整性校验",
            description="补全影视元数据，并校验剧集季数、集数和文件完整性。",
            schedule_type="daily",
            default_schedule_time="12:00",
        ),
        TaskDefinition(
            key="catalog_cleanup",
            label="全库孤儿清理",
            description="清理已失去有效媒体来源的孤儿文件和目录。",
            schedule_type="daily",
            default_schedule_time="03:30",
        ),
        TaskDefinition(
            key="search_index_prefetch",
            label="搜索索引预抓取",
            description="增量抓取启用频道的最近更新，加快目标搜索命中。",
            schedule_type="interval",
            default_interval_minutes=360,
        ),
        TaskDefinition(
            key="tmdb_sync",
            label="热门影视同步",
            description="同步热门电影、剧集与豆瓣 Top250 目标，并更新精选目录。",
            schedule_type="daily",
            default_schedule_time="14:00",
        ),
    )
}

TASK_LABELS = {
    key: definition.label for key, definition in TASK_DEFINITIONS.items()
}

DEPRECATED_TASK_KEYS = {
    "quark_share_expand",
    "emby_refresh",
    "catalog_target_sync",
}


def _valid_daily_time(value: str | None) -> bool:
    if value is None or len(value) != 5 or value[2] != ":":
        return False
    try:
        hour, minute = (int(part) for part in value.split(":"))
    except ValueError:
        return False
    return 0 <= hour <= 23 and 0 <= minute <= 59


def apply_task_defaults(state: TaskState, definition: TaskDefinition) -> None:
    if state.schedule_type != definition.schedule_type:
        # Legacy rows may still carry the old hard-coded scheduler's next run.
        # Clear it only while initializing the new persisted schedule.
        state.next_run_at = None
    state.label = definition.label
    state.schedule_type = definition.schedule_type
    if definition.schedule_type == "daily":
        if not _valid_daily_time(state.schedule_time):
            state.schedule_time = definition.default_schedule_time
        state.interval_minutes = None
    else:
        if (
            state.interval_minutes is None
            or state.interval_minutes < 5
            or state.interval_minutes > 1440
        ):
            state.interval_minutes = definition.default_interval_minutes
        state.schedule_time = None


def task_next_run_at(
    state: TaskState,
    *,
    now: datetime | None = None,
) -> datetime:
    definition = TASK_DEFINITIONS[state.key]
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    if definition.schedule_type == "interval":
        minutes = state.interval_minutes or definition.default_interval_minutes
        assert minutes is not None
        return current.astimezone(timezone.utc) + timedelta(minutes=minutes)

    schedule_time = state.schedule_time or definition.default_schedule_time
    assert schedule_time is not None
    hour, minute = (int(part) for part in schedule_time.split(":"))
    local_now = current.astimezone(TASK_TIMEZONE)
    candidate = local_now.replace(
        hour=hour,
        minute=minute,
        second=0,
        microsecond=0,
    )
    if candidate <= local_now:
        candidate += timedelta(days=1)
    return candidate.astimezone(timezone.utc)


async def wake_task_soon(
    session: AsyncSession,
    key: str,
    *,
    now: datetime | None = None,
) -> bool:
    """Move an enabled task's next automatic run forward without creating a manual run."""
    state = (
        await session.execute(
            select(TaskState).where(TaskState.key == key).with_for_update()
        )
    ).scalar_one_or_none()
    if state is None:
        state = await get_task_state(session, key)
    if state.paused:
        return False
    wake_at = now or datetime.now(timezone.utc)
    if wake_at.tzinfo is None:
        wake_at = wake_at.replace(tzinfo=timezone.utc)
    state.next_run_at = wake_at.astimezone(timezone.utc)
    await session.flush()
    return True


async def ensure_task_states(session: AsyncSession) -> None:
    await session.execute(
        delete(TaskState).where(TaskState.key.in_(DEPRECATED_TASK_KEYS))
    )
    states = {
        state.key: state
        for state in (await session.execute(select(TaskState))).scalars().all()
    }
    for key, definition in TASK_DEFINITIONS.items():
        state = states.get(key)
        if state is None:
            state = TaskState(key=key, label=definition.label)
            session.add(state)
        apply_task_defaults(state, definition)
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
        definition = TASK_DEFINITIONS[key]
        state = TaskState(key=key, label=definition.label)
        session.add(state)
        apply_task_defaults(state, definition)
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
