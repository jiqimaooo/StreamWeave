"""Persistent task progress and structured system events."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.logging import redact_text, safe_dict
from internal.db.models import SystemEvent, TaskState


TASK_TIMEZONE_NAME = "Asia/Shanghai"
TASK_TIMEZONE = ZoneInfo(TASK_TIMEZONE_NAME)


@dataclass(frozen=True)
class TaskDefinition:
    key: str
    label: str
    description: str
    schedule_type: Literal["daily", "weekly", "cron"]
    default_schedule_time: str | None = None
    default_cron_expression: str | None = None
    default_paused: bool = False


TASK_DEFINITIONS = {
    definition.key: definition
    for definition in (
        TaskDefinition(
            key="tmdb_sync",
            label="影视更新与补库",
            description="同步热门榜单，按需更新搜索索引，并按入库设置补充资源和更新精选目录。",
            schedule_type="daily",
            default_schedule_time="14:00",
        ),
        TaskDefinition(
            key="catalog_supplement",
            label="资源补库",
            description="为待处理影视定向搜索可用资源，入库后刷新媒体库。",
            schedule_type="cron",
            default_cron_expression="0 * * * *",
        ),
        TaskDefinition(
            key="catalog_metadata",
            label="元数据与剧集完整性校验",
            description="补全影视元数据，并校验剧集季数、集数和文件完整性。",
            schedule_type="daily",
            default_schedule_time="12:00",
        ),
        TaskDefinition(
            key="search_index_prefetch",
            label="搜索索引预抓取",
            description="增量抓取启用频道的最近更新，加快目标搜索命中。",
            schedule_type="cron",
            default_cron_expression="0 */6 * * *",
        ),
        TaskDefinition(
            key="catalog_cleanup",
            label="全库孤儿清理",
            description="失效来源先定向补搜；明确未找到或无法搜索时清理孤儿文件和目录。",
            schedule_type="daily",
            default_schedule_time="03:30",
        ),
        TaskDefinition(
            key="resource_availability",
            label="全库维护",
            description="全库检查资源、资料和缺集，统一补源后校准目录并清理孤儿入口；待修复和状态不明的作品保留。",
            schedule_type="cron",
            default_cron_expression="0 * * * *",
        ),
        TaskDefinition(
            key="quality_upgrade",
            label="画质自动洗版",
            description="按勾选的媒体库扫描存量影视，从 4K 原盘/REMUX 到 1080p 蓝光只升不降，原地替换并刷新 Emby。",
            schedule_type="weekly",
            default_schedule_time="04:00",
            default_paused=True,
        ),
        TaskDefinition(
            key="quark_cache_cleanup",
            label="夸克缓存清理",
            description="按保留时间或播放后宽限期清理 StreamWeave 转存的夸克缓存副本。",
            schedule_type="cron",
            default_cron_expression="0 * * * *",
            default_paused=True,
        ),
    )
}

SCHEDULED_TASK_KEYS = (
    "resource_availability",
    "tmdb_sync",
    "quality_upgrade",
    "quark_cache_cleanup",
)
INTERNAL_TASK_KEYS = set(TASK_DEFINITIONS) - set(SCHEDULED_TASK_KEYS)
TASK_LABELS = {key: TASK_DEFINITIONS[key].label for key in SCHEDULED_TASK_KEYS}

MANUAL_TASK_KEY = "resource_match_audit"
MANUAL_TASK_LABEL = "历史资源匹配审计"
MANUAL_TASK_DESCRIPTION = (
    "检查已匹配资源的来源标题是否与媒体标题、原名一致；扫描只读，修复需人工确认。"
)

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


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _default_schedule_start_at(
    definition: TaskDefinition,
    *,
    now: datetime | None = None,
) -> datetime:
    current = _aware_utc(now or datetime.now(timezone.utc))
    local_now = current.astimezone(TASK_TIMEZONE)
    if definition.default_schedule_time:
        hour, minute = (
            int(part) for part in definition.default_schedule_time.split(":")
        )
        candidate = local_now.replace(
            hour=hour,
            minute=minute,
            second=0,
            microsecond=0,
        )
        if candidate <= local_now:
            candidate += timedelta(days=1)
        return candidate.astimezone(timezone.utc)
    return (
        local_now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    ).astimezone(timezone.utc)


def _cron_fields(expression: str | None) -> tuple[str, str, str, str, str]:
    fields = tuple((expression or "").split())
    if len(fields) != 5:
        raise ValueError("Cron 表达式必须包含 5 个字段")
    return fields  # type: ignore[return-value]


def apply_task_defaults(state: TaskState, definition: TaskDefinition) -> None:
    state.label = definition.label
    if (
        state.schedule_type in {"daily", "weekly", "monthly", "cron"}
        and state.schedule_start_at is not None
    ):
        if state.schedule_type != "cron" or state.cron_expression:
            return

    legacy_next_run = state.next_run_at
    state.schedule_type = definition.schedule_type
    state.schedule_start_at = legacy_next_run or _default_schedule_start_at(
        definition
    )
    state.cron_expression = definition.default_cron_expression
    # Retain the columns for rolling-upgrade compatibility, but new schedules
    # are fully represented by the start date and recurrence fields above.
    if definition.schedule_type == "daily":
        if not _valid_daily_time(state.schedule_time):
            state.schedule_time = definition.default_schedule_time
        state.interval_minutes = None
    else:
        state.schedule_time = None
        state.interval_minutes = None


def task_trigger(state: TaskState) -> CronTrigger:
    if state.schedule_start_at is None:
        definition = TASK_DEFINITIONS[state.key]
        state.schedule_start_at = _default_schedule_start_at(definition)
    local_start = _aware_utc(state.schedule_start_at).astimezone(TASK_TIMEZONE)
    common = {
        "hour": local_start.hour,
        "minute": local_start.minute,
        "start_date": local_start,
        "timezone": TASK_TIMEZONE,
    }
    if state.schedule_type == "daily":
        return CronTrigger(**common)
    if state.schedule_type == "weekly":
        return CronTrigger(day_of_week=local_start.weekday(), **common)
    if state.schedule_type == "monthly":
        return CronTrigger(day=local_start.day, **common)
    if state.schedule_type == "cron":
        minute, hour, day, month, day_of_week = _cron_fields(
            state.cron_expression
        )
        return CronTrigger(
            minute=minute,
            hour=hour,
            day=day,
            month=month,
            day_of_week=day_of_week,
            start_date=local_start,
            timezone=TASK_TIMEZONE,
        )
    raise ValueError(f"Unsupported schedule type: {state.schedule_type}")


def task_next_run_at(
    state: TaskState,
    *,
    now: datetime | None = None,
) -> datetime:
    current = _aware_utc(now or datetime.now(timezone.utc))
    next_run = task_trigger(state).get_next_fire_time(None, current)
    if next_run is None:
        raise ValueError("当前调度规则没有可执行的下一次时间")
    return next_run.astimezone(timezone.utc)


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


async def _insert_task_state(session: AsyncSession, **values) -> TaskState:
    # First API requests and worker startups can race to create these rows.
    if session.bind.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    await session.execute(insert(TaskState).values(**values).on_conflict_do_nothing(index_elements=["key"]))
    return await session.get(TaskState, values["key"])


async def ensure_task_states(session: AsyncSession) -> None:
    await session.execute(
        delete(TaskState).where(TaskState.key.in_(DEPRECATED_TASK_KEYS))
    )
    states = {
        state.key: state
        for state in (await session.execute(select(TaskState))).scalars().all()
    }
    update_state = states.get("tmdb_sync")
    if update_state is not None and not update_state.task_config:
        supplement = states.get("catalog_supplement")
        update_state.task_config = json.dumps({"auto_catalog": bool(supplement and not supplement.paused)})
    for key, definition in TASK_DEFINITIONS.items():
        state = states.get(key)
        if state is None:
            state = await _insert_task_state(
                session, key=key, label=definition.label, paused=definition.default_paused,
            )
        if key == "quark_cache_cleanup" and not state.task_config:
            state.task_config = json.dumps(
                {
                    "mode": "time",
                    "retention_hours": 72,
                    "playback_grace_hours": 2,
                },
                separators=(",", ":"),
            )
        if key == "quality_upgrade" and not state.task_config:
            from internal.discovery.quality_upgrade import QualityUpgradeConfig

            state.task_config = QualityUpgradeConfig().model_dump_json()
        apply_task_defaults(state, definition)
        if key == "tmdb_sync" and not state.task_config:
            state.task_config = '{"auto_catalog":false}'
        if key in INTERNAL_TASK_KEYS:
            state.paused = True
            state.next_run_at = None
            if key != "catalog_supplement":
                state.run_requested = False
    await ensure_manual_task_state(session)
    await session.flush()


async def ensure_manual_task_state(session: AsyncSession) -> TaskState:
    """Create the persisted state for a manual-only maintenance operation."""
    state = await session.get(TaskState, MANUAL_TASK_KEY)
    if state is None:
        state = await _insert_task_state(
            session, key=MANUAL_TASK_KEY, label=MANUAL_TASK_LABEL,
            status="idle", phase="尚未运行", paused=True,
        )
    else:
        state.label = MANUAL_TASK_LABEL
    await session.flush()
    return state


async def recover_interrupted_tasks(session: AsyncSession) -> int:
    """Recover only expired owners; another healthy worker may still be running."""
    now = datetime.now(timezone.utc)
    result = await session.execute(
        update(TaskState).execution_options(synchronize_session=False).where(
            TaskState.status == "running",
            or_(TaskState.run_owner.is_(None), TaskState.lease_expires_at.is_(None),
                TaskState.lease_expires_at <= now),
        ).values(
            status="interrupted", phase="任务所有权过期，等待下次运行",
            last_error="Worker 未能续约，任务已中断", last_finished_at=now,
            run_owner=None, lease_expires_at=None, cancel_requested=False,
        )
    )
    return result.rowcount


async def get_task_state(session: AsyncSession, key: str) -> TaskState:
    state = await session.get(TaskState, key)
    if state is None:
        if key == MANUAL_TASK_KEY:
            return await ensure_manual_task_state(session)
        definition = TASK_DEFINITIONS[key]
        state = await _insert_task_state(
            session, key=key, label=definition.label, paused=definition.default_paused,
        )
        if key == "quark_cache_cleanup":
            state.task_config = json.dumps(
                {
                    "mode": "time",
                    "retention_hours": 72,
                    "playback_grace_hours": 2,
                },
                separators=(",", ":"),
            )
        if key == "quality_upgrade":
            from internal.discovery.quality_upgrade import QualityUpgradeConfig

            state.task_config = QualityUpgradeConfig().model_dump_json()
        apply_task_defaults(state, definition)
        await session.flush()
    return state


async def request_task_run(
    session: AsyncSession,
    key: str,
    *,
    retry: bool = False,
) -> TaskState:
    """Queue one run without changing the task's saved schedule switch."""
    state = await get_task_state(session, key)
    state.cancel_requested = False
    state.run_requested = True
    if state.status != "running":
        state.status = "queued"
        state.phase = "等待执行"
    if retry:
        state.retry_requested = True
        state.last_error = None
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
    payload = (
        json.dumps(safe_dict(detail), ensure_ascii=False)
        if isinstance(detail, dict)
        else redact_text(detail) if isinstance(detail, str) else detail
    )
    session.add(
        SystemEvent(
            level=level,
            module=module,
            event_type=event_type,
            task_key=task_key,
            message=redact_text(message),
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
    from internal.task_execution import current_task_owner
    from internal.common.leases import LeaseLost

    owner = current_task_owner.get()
    if owner is not None and owner[0] == key:
        state = (await session.execute(select(TaskState).where(
            TaskState.key == key, TaskState.run_owner == owner[1],
        ).with_for_update())).scalar_one_or_none()
        if state is None:
            raise LeaseLost("Task ownership changed before progress publication")
    else:
        state = await get_task_state(session, key)
    if status is not None:
        state.status = status
    if phase is not None:
        state.phase = redact_text(phase)
    if completed is not None:
        state.completed = completed
    if total is not None:
        state.total = total
    if success_count is not None:
        state.success_count = success_count
    if failure_count is not None:
        state.failure_count = failure_count
    if last_error is not None:
        state.last_error = redact_text(last_error)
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
        state.eta_seconds = int(remaining * 3600 / state.rate_per_hour) if state.rate_per_hour and remaining > 0 else 0
    elif completed and not finished and state.last_started_at is not None:
        elapsed = (datetime.now(timezone.utc) - _aware_utc(state.last_started_at)).total_seconds()
        if elapsed >= 1.0:
            rate = int(completed * 3600 / elapsed)
            if rate > 0:
                state.rate_per_hour = rate
                remaining = max(0, state.total - state.completed)
                state.eta_seconds = int(remaining * 3600 / rate) if remaining > 0 else 0
    if finished:
        state.last_finished_at = datetime.now(timezone.utc)
        state.eta_seconds = 0
        # Requests made during a run belong to the next run and must survive.
        state.cancel_requested = False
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
