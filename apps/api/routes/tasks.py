from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, StrictBool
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
    request_task_run,
    task_next_run_at,
)
from internal.transfer.cache_cleanup import CacheCleanupConfig

router = APIRouter(prefix="/tasks", tags=["tasks"])


def _serialize(row: TaskState, catalog: dict | None = None) -> dict:
    definition = TASK_DEFINITIONS[row.key]
    last_error = row.last_error
    if last_error == "worker restarted before the task completed":
        last_error = "Worker 重启前任务尚未完成"
    cache_cleanup = None
    if row.key == "quark_cache_cleanup":
        try:
            config = json.loads(row.task_config or "{}")
        except (TypeError, ValueError):
            config = {}
        try:
            result = json.loads(row.result_detail or "null")
        except (TypeError, ValueError):
            result = None
        if isinstance(result, dict):
            result = {
                key: value
                for key, value in result.items()
                if not str(key).startswith("_")
            }
        cache_cleanup = {"config": config, "result": result}
    return {
        "key": row.key,
        "label": row.label,
        "description": definition.description,
        "enabled": not row.paused,
        "schedule_type": row.schedule_type,
        "schedule_time": row.schedule_time,
        "interval_minutes": row.interval_minutes,
        "schedule_start_at": row.schedule_start_at,
        "cron_expression": row.cron_expression,
        "timezone": TASK_TIMEZONE_NAME,
        "status": row.status,
        "stop_requested": row.cancel_requested,
        "phase": row.phase,
        "completed": row.completed,
        "total": row.total,
        "success_count": row.success_count,
        "failure_count": row.failure_count,
        "rate_per_hour": row.rate_per_hour,
        "eta_seconds": row.eta_seconds,
        "last_error": last_error,
        "last_started_at": row.last_started_at,
        "last_finished_at": row.last_finished_at,
        "next_run_at": row.next_run_at,
        "updated_at": row.updated_at,
        "heartbeat_at": row.heartbeat_at,
        "catalog": catalog,
        "cache_cleanup": cache_cleanup,
    }


class TaskSchedulePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool | None = None
    schedule_type: Literal["daily", "weekly", "monthly", "cron"] | None = None
    schedule_start_at: datetime | None = None
    cron_expression: str | None = None
    confirm_destructive: StrictBool | None = None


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
    if "confirm_destructive" in fields and key != "quark_cache_cleanup":
        raise HTTPException(status_code=422, detail="当前任务不接受清理确认")

    schedule_fields = {
        "schedule_type",
        "schedule_start_at",
        "cron_expression",
    }
    if fields & schedule_fields:
        if payload.schedule_type is None or payload.schedule_start_at is None:
            raise HTTPException(
                status_code=422,
                detail="保存计划时必须同时提供起始日期时间和重复方式",
            )
        if payload.schedule_start_at.tzinfo is None:
            raise HTTPException(
                status_code=422,
                detail="起始日期时间必须包含时区",
            )
        if payload.schedule_type == "cron":
            expression = " ".join((payload.cron_expression or "").split())
            if len(expression.split()) != 5:
                raise HTTPException(
                    status_code=422,
                    detail="Cron 表达式必须包含 5 个字段",
                )
        elif payload.cron_expression not in {None, ""}:
            raise HTTPException(
                status_code=422,
                detail="仅自定义计划接受 Cron 表达式",
            )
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
    repair_status_rows = (
        await db.execute(
            select(CatalogTarget.status, func.count())
            .where(CatalogTarget.source == "repair")
            .group_by(CatalogTarget.status)
        )
    ).all()
    repair_counts = {
        status.value: int(count) for status, count in repair_status_rows
    }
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
    payloads = []
    supplement = by_key["catalog_supplement"]
    for key in TASK_LABELS:
        payload = _serialize(
            by_key[key], catalog if key == "catalog_supplement" else None
        )
        cleanup_waiting_for_supplement = (
            key == "catalog_cleanup"
            and payload["status"] == "running"
            and payload["total"] == 0
            and supplement.status == "running"
        )
        if cleanup_waiting_for_supplement:
            repair_total = sum(repair_counts.values())
            repair_completed = (
                repair_counts.get("matched", 0)
                + repair_counts.get("not_found", 0)
            )
            repair_phase = (
                f"正在补搜失效资源 {repair_completed}/{repair_total}"
                if repair_total
                else "正在补搜失效资源"
            )
            payload.update(
                phase=(
                    f"{repair_phase} · "
                    f"{supplement.phase or '正在处理'}"
                ),
                completed=(
                    repair_completed if repair_total else supplement.completed
                ),
                total=repair_total or supplement.total,
                rate_per_hour=supplement.rate_per_hour,
                eta_seconds=supplement.eta_seconds,
            )
        payloads.append(payload)
    return payloads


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
        if (
            key == "quark_cache_cleanup"
            and not paused
            and state.paused
            and payload.confirm_destructive is not True
        ):
            raise HTTPException(
                status_code=422,
                detail="启用夸克缓存定时清理前必须明确确认会实际删除缓存副本",
            )
        changed = changed or state.paused != paused
        state.paused = paused
    schedule_changed = bool(
        fields & {"schedule_type", "schedule_start_at", "cron_expression"}
    )
    validated_next_run = None
    if schedule_changed:
        assert payload.schedule_type is not None
        assert payload.schedule_start_at is not None
        start_at = payload.schedule_start_at.astimezone(timezone.utc)
        cron_expression = (
            " ".join((payload.cron_expression or "").split())
            if payload.schedule_type == "cron"
            else None
        )
        changed = changed or (
            state.schedule_type != payload.schedule_type
            or state.schedule_start_at != start_at
            or state.cron_expression != cron_expression
        )
        state.schedule_type = payload.schedule_type
        state.schedule_start_at = start_at
        state.cron_expression = cron_expression
        state.schedule_time = None
        state.interval_minutes = None
        try:
            validated_next_run = task_next_run_at(state)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    if state.paused:
        state.next_run_at = None
    elif changed or state.next_run_at is None:
        state.next_run_at = validated_next_run or task_next_run_at(state)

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
            "schedule_start_at": (
                state.schedule_start_at.isoformat()
                if state.schedule_start_at
                else None
            ),
            "cron_expression": state.cron_expression,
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
        state = await request_task_run(db, key)
    elif command == "retry":
        state = await request_task_run(db, key, retry=True)
    elif command == "stop":
        state.run_requested = False
        state.retry_requested = False
        if state.status == "running":
            state.cancel_requested = True
            state.phase = "正在停止"
        else:
            state.cancel_requested = False
            state.status = "interrupted"
            state.phase = "已停止"
    await add_event(
        db, level="info", module="tasks", event_type=f"task.{command}",
        task_key=key, message=f"{state.label}：{command}",
    )
    await db.flush()
    await db.refresh(state)
    return _serialize(state)


@router.post("/{key}/run")
async def run_task(key: str, db: DbSession, admin: CurrentAdmin):
    if key == "quark_cache_cleanup":
        await ensure_task_states(db)
        state = await db.get(TaskState, key)
        assert state is not None
        state.run_payload = json.dumps(
            {"dry_run": True}, separators=(",", ":")
        )
    return await _command(key, "run", db)


class CacheCleanupConfigPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["time", "after_playback"]
    retention_hours: Literal[24, 72, 168, 720]
    playback_grace_hours: int


class CacheCleanupConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preview_token: str


@router.patch("/quark_cache_cleanup/cache-cleanup/config")
async def update_cache_cleanup_config(
    payload: CacheCleanupConfigPatch,
    db: DbSession,
    admin: CurrentAdmin,
):
    config = CacheCleanupConfig(**payload.model_dump())
    try:
        config.validate()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await ensure_task_states(db)
    state = await db.get(TaskState, "quark_cache_cleanup")
    assert state is not None
    state.task_config = json.dumps(payload.model_dump(), separators=(",", ":"))
    state.result_detail = None
    await add_event(
        db,
        level="info",
        module="tasks",
        event_type="task.cache_cleanup.config.updated",
        task_key=state.key,
        message="夸克缓存清理配置已更新",
        detail=payload.model_dump(),
    )
    await db.flush()
    await db.refresh(state)
    return _serialize(state)


@router.post("/quark_cache_cleanup/cache-cleanup/confirm")
async def confirm_cache_cleanup(
    payload: CacheCleanupConfirm,
    db: DbSession,
    admin: CurrentAdmin,
):
    await ensure_task_states(db)
    state = await db.get(TaskState, "quark_cache_cleanup")
    assert state is not None
    try:
        result = json.loads(state.result_detail or "{}")
    except (TypeError, ValueError):
        result = {}
    expires = result.get("preview_expires_at")
    try:
        expires_at = datetime.fromisoformat(str(expires))
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        expires_at = datetime.min.replace(tzinfo=timezone.utc)
    if (
        not payload.preview_token
        or payload.preview_token != result.get("preview_token")
        or expires_at <= datetime.now(timezone.utc)
    ):
        raise HTTPException(status_code=409, detail="清理预览已失效，请重新 dry-run")
    if state.status in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="清理任务正在执行")
    state.run_payload = json.dumps(
        {
            "dry_run": False,
            "preview_token": payload.preview_token,
        },
        separators=(",", ":"),
    )
    state = await request_task_run(db, state.key)
    await add_event(
        db,
        level="warning",
        module="tasks",
        event_type="task.cache_cleanup.confirmed",
        task_key=state.key,
        message="已确认删除本次预览中的夸克缓存副本",
    )
    await db.flush()
    await db.refresh(state)
    return _serialize(state)


@router.post("/{key}/pause")
async def pause_task(key: str, db: DbSession, admin: CurrentAdmin):
    return await _command(key, "pause", db)


@router.post("/{key}/resume")
async def resume_task(key: str, db: DbSession, admin: CurrentAdmin):
    return await _command(key, "resume", db)


@router.post("/{key}/retry")
async def retry_task(key: str, db: DbSession, admin: CurrentAdmin):
    if key == "quark_cache_cleanup":
        await ensure_task_states(db)
        state = await db.get(TaskState, key)
        assert state is not None
        state.run_payload = json.dumps(
            {"dry_run": True}, separators=(",", ":")
        )
    return await _command(key, "retry", db)


@router.post("/{key}/stop")
async def stop_task(key: str, db: DbSession, admin: CurrentAdmin):
    return await _command(key, "stop", db)
