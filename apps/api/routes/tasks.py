from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt
from sqlalchemy import func, or_, select

from apps.api.deps import CurrentAdmin, DbSession
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    MediaSource,
    SourceStatus,
    TaskState,
)
from internal.monitoring import (
    TASK_DEFINITIONS,
    TASK_LABELS,
    TASK_TIMEZONE_NAME,
    add_event,
    ensure_task_states,
    task_next_run_at,
)

router = APIRouter(prefix="/tasks", tags=["tasks"])


def _serialize(row: TaskState, catalog: dict | None = None) -> dict:
    definition = TASK_DEFINITIONS[row.key]
    return {
        "key": row.key,
        "label": row.label,
        "description": definition.description,
        "enabled": not row.paused,
        "schedule_type": row.schedule_type,
        "schedule_time": row.schedule_time,
        "interval_minutes": row.interval_minutes,
        "timezone": TASK_TIMEZONE_NAME,
        "status": row.status,
        "phase": row.phase,
        "completed": row.completed,
        "total": row.total,
        "success_count": row.success_count,
        "failure_count": row.failure_count,
        "rate_per_hour": row.rate_per_hour,
        "eta_seconds": row.eta_seconds,
        "last_error": row.last_error,
        "last_started_at": row.last_started_at,
        "last_finished_at": row.last_finished_at,
        "next_run_at": row.next_run_at,
        "updated_at": row.updated_at,
        "catalog": catalog,
    }


class TaskSchedulePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool | None = None
    schedule_time: str | None = None
    interval_minutes: StrictInt | None = None


def _validate_schedule_patch(
    key: str,
    payload: TaskSchedulePatch,
) -> set[str]:
    if key not in TASK_DEFINITIONS:
        raise HTTPException(status_code=404, detail="计划任务不存在")
    fields = payload.model_fields_set
    if not fields:
        raise HTTPException(status_code=422, detail="没有需要保存的调度设置")
    if "enabled" in fields and payload.enabled is None:
        raise HTTPException(status_code=422, detail="enabled 必须是布尔值")

    definition = TASK_DEFINITIONS[key]
    if definition.schedule_type == "daily":
        if "interval_minutes" in fields:
            raise HTTPException(status_code=422, detail="每日任务不接受执行间隔")
        if "schedule_time" in fields:
            value = payload.schedule_time
            if (
                value is None
                or len(value) != 5
                or value[2] != ":"
                or not value[:2].isdigit()
                or not value[3:].isdigit()
                or int(value[:2]) > 23
                or int(value[3:]) > 59
            ):
                raise HTTPException(status_code=422, detail="每日执行时刻必须为合法的 HH:mm")
    else:
        if "schedule_time" in fields:
            raise HTTPException(status_code=422, detail="间隔任务不接受每日执行时刻")
        if "interval_minutes" in fields:
            value = payload.interval_minutes
            if value is None or isinstance(value, bool) or not 5 <= value <= 1440:
                raise HTTPException(status_code=422, detail="执行间隔必须为 5–1440 分钟")
    return fields


@router.get("")
async def list_tasks(db: DbSession, admin: CurrentAdmin):
    await ensure_task_states(db)
    rows = (await db.execute(select(TaskState))).scalars().all()
    by_key = {row.key: row for row in rows}
    status_rows = (
        await db.execute(
            select(CatalogTarget.status, func.count()).group_by(CatalogTarget.status)
        )
    ).all()
    counts = {status.value: int(count) for status, count in status_rows}
    now = datetime.now(timezone.utc)
    ready = int(
        (
            await db.execute(
                select(func.count()).select_from(CatalogTarget).where(
                    CatalogTarget.status.in_([
                        CatalogTargetStatus.pending,
                        CatalogTargetStatus.not_found,
                    ]),
                    or_(
                        CatalogTarget.next_search_at.is_(None),
                        CatalogTarget.next_search_at <= now,
                    ),
                )
            )
        ).scalar()
        or 0
    )
    unresolved_shares = int(
        (
            await db.execute(
                select(func.count()).select_from(MediaSource).where(
                    MediaSource.provider == "quark",
                    MediaSource.status != SourceStatus.invalid,
                    MediaSource.share_url.is_not(None),
                    or_(
                        MediaSource.share_file_id.is_(None),
                        MediaSource.share_file_id == "",
                    ),
                )
            )
        ).scalar()
        or 0
    )
    processed = counts.get("matched", 0) + counts.get("not_found", 0)
    catalog = {
        "total": sum(counts.values()),
        "matched": counts.get("matched", 0),
        "pending": counts.get("pending", 0),
        "not_found": counts.get("not_found", 0),
        "processed": processed,
        "ready": ready,
        "unresolved_shares": unresolved_shares,
        "waiting_retry": max(0, (counts.get("pending", 0) + counts.get("not_found", 0)) - ready),
    }
    return [
        _serialize(by_key[key], catalog if key == "catalog_supplement" else None)
        for key in TASK_LABELS
    ]


@router.patch("/{key}/schedule")
async def update_task_schedule(
    key: str,
    payload: TaskSchedulePatch,
    db: DbSession,
    admin: CurrentAdmin,
):
    fields = _validate_schedule_patch(key, payload)
    await ensure_task_states(db)
    state = await db.get(TaskState, key)
    assert state is not None

    changed = False
    if "enabled" in fields:
        paused = not bool(payload.enabled)
        changed = changed or state.paused != paused
        state.paused = paused
    if "schedule_time" in fields:
        changed = changed or state.schedule_time != payload.schedule_time
        state.schedule_time = payload.schedule_time
    if "interval_minutes" in fields:
        changed = changed or state.interval_minutes != payload.interval_minutes
        state.interval_minutes = payload.interval_minutes

    if state.paused:
        state.next_run_at = None
    elif changed or state.next_run_at is None:
        state.next_run_at = task_next_run_at(state)

    await add_event(
        db,
        level="info",
        module="tasks",
        event_type="task.schedule.updated",
        task_key=key,
        message=f"{state.label}调度设置已更新",
        detail={
            "enabled": not state.paused,
            "schedule_type": state.schedule_type,
            "schedule_time": state.schedule_time,
            "interval_minutes": state.interval_minutes,
            "timezone": TASK_TIMEZONE_NAME,
        },
    )
    await db.flush()
    await db.refresh(state)
    return _serialize(state)


async def _command(key: str, command: str, db: DbSession) -> dict:
    if key not in TASK_LABELS:
        raise HTTPException(status_code=404, detail="计划任务不存在")
    await ensure_task_states(db)
    state = await db.get(TaskState, key)
    assert state is not None
    if command == "pause":
        state.paused = True
        state.next_run_at = None
    elif command == "resume":
        state.paused = False
        state.next_run_at = task_next_run_at(state)
    elif command == "run":
        state.run_requested = True
    elif command == "retry":
        state.retry_requested = True
        state.run_requested = True
        state.last_error = None
    await add_event(
        db, level="info", module="tasks", event_type=f"task.{command}",
        task_key=key, message=f"{state.label}：{command}",
    )
    await db.flush()
    await db.refresh(state)
    return _serialize(state)


@router.post("/{key}/run")
async def run_task(key: str, db: DbSession, admin: CurrentAdmin):
    return await _command(key, "run", db)


@router.post("/{key}/pause")
async def pause_task(key: str, db: DbSession, admin: CurrentAdmin):
    return await _command(key, "pause", db)


@router.post("/{key}/resume")
async def resume_task(key: str, db: DbSession, admin: CurrentAdmin):
    return await _command(key, "resume", db)


@router.post("/{key}/retry")
async def retry_task(key: str, db: DbSession, admin: CurrentAdmin):
    return await _command(key, "retry", db)
