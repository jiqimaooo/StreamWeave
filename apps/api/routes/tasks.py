from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy import select

from apps.api.deps import CurrentAdmin, DbSession
from internal.db.models import TaskState

from internal.monitoring import (
    TASK_DEFINITIONS,
    TASK_LABELS,
    TASK_TIMEZONE_NAME,
    SCHEDULED_TASK_KEYS,
    add_event,
    ensure_task_states,
    request_task_run,
    task_next_run_at,
)
from internal.transfer.cache_cleanup import CacheCleanupConfig
from internal.playback.resource_check import ResourceCheckConfig
from internal.discovery.quality_upgrade import (
    QUALITY_UPGRADE_LIBRARIES,
    QUALITY_UPGRADE_TASK_KEY,
    QualityUpgradeConfig,
    parse_quality_upgrade_config,
)
from internal.security.audit import record_audit_log

router = APIRouter(prefix="/tasks", tags=["tasks"])


def _json_dict(raw: str | None) -> dict:
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _serialize(row: TaskState, catalog: dict | None = None) -> dict:
    definition = TASK_DEFINITIONS[row.key]
    last_error = row.last_error
    if last_error == "worker restarted before the task completed":
        last_error = "Worker 重启前任务尚未完成"
    cache_cleanup = None
    detail = _json_dict(row.result_detail)
    task_config = _json_dict(row.task_config)
    if row.key == "quark_cache_cleanup":
        result = {
            key: value
            for key, value in detail.items()
            if not str(key).startswith("_")
        } if detail else None
        cache_cleanup = {"config": task_config, "result": result}
    resource_check = None
    if row.key == "resource_availability":
        try:
            rc_config = ResourceCheckConfig.model_validate(task_config).model_dump()
        except Exception:  # noqa: BLE001
            rc_config = ResourceCheckConfig().model_dump()
        resource_check = {
            "config": rc_config,
            "result": {key: value for key, value in detail.items() if not str(key).startswith("_")} if detail else None,
        }
    quality_upgrade = None
    if row.key == QUALITY_UPGRADE_TASK_KEY:
        qu_config = parse_quality_upgrade_config(task_config).model_dump()
        quality_upgrade = {
            "config": qu_config,
            "libraries_meta": list(QUALITY_UPGRADE_LIBRARIES),
            "result": {
                key: value
                for key, value in detail.items()
                if not str(key).startswith("_")
            }
            if detail
            else None,
        }
    douban_wish = None
    if row.key == "douban_wish_sync":
        douban_wish = {
            "result": {
                key: value
                for key, value in detail.items()
                if not str(key).startswith("_")
            }
            if detail
            else None,
        }
    workflow = detail.get("_workflow") if isinstance(detail.get("_workflow"), dict) else {}
    workflow_stages = workflow.get("stages") if isinstance(workflow.get("stages"), dict) else {}
    stages = [{"key": key, **{field: stage[field] for field in (
        "label", "status", "message", "completed", "failed") if field in stage},
        "summary": {field: value for field, value in (stage.get("result") or {}).items()
                    if field in {"removed", "protected", "pending", "repair_queued", "not_found"}},
    } for key, stage in workflow_stages.items() if isinstance(stage, dict)]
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
        "resource_check": resource_check,
        "quality_upgrade": quality_upgrade,
        "douban_wish": douban_wish,
        "stages": stages,
        "catalog_update": {"auto_catalog": bool(task_config.get("auto_catalog"))} if row.key == "tmdb_sync" else None,
    }


class TaskSchedulePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool | None = None
    schedule_type: Literal["daily", "weekly", "monthly", "cron"] | None = None
    schedule_start_at: datetime | None = None
    cron_expression: str | None = None
    confirm_destructive: StrictBool | None = None
    resource_check: ResourceCheckConfig | None = None
    quality_upgrade: QualityUpgradeConfig | None = None
    auto_catalog: StrictBool | None = None


def _validate_schedule_patch(
    key: str,
    payload: TaskSchedulePatch,
) -> set[str]:
    if key not in SCHEDULED_TASK_KEYS:
        raise HTTPException(status_code=404, detail="计划任务不存在")
    fields = payload.model_fields_set
    if not fields:
        raise HTTPException(status_code=422, detail="没有需要保存的调度设置")
    if "enabled" in fields and payload.enabled is None:
        raise HTTPException(status_code=422, detail="enabled 必须是布尔值")
    if "confirm_destructive" in fields and key != "quark_cache_cleanup":
        raise HTTPException(status_code=422, detail="当前任务不接受清理确认")
    if "resource_check" in fields and (key != "resource_availability" or payload.resource_check is None):
        raise HTTPException(status_code=422, detail="仅资源巡检任务接受有效的巡检设置")
    if "quality_upgrade" in fields and (key != QUALITY_UPGRADE_TASK_KEY or payload.quality_upgrade is None):
        raise HTTPException(status_code=422, detail="仅画质自动洗版任务接受有效的洗版设置")
    if "auto_catalog" in fields and (key != "tmdb_sync" or payload.auto_catalog is None):
        raise HTTPException(status_code=422, detail="仅影视更新任务接受有效的自动入库设置")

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
    rows = (await db.execute(select(TaskState).where(TaskState.key.in_(TASK_LABELS)))).scalars().all()
    by_key = {row.key: row for row in rows}
    return [_serialize(by_key[key]) for key in TASK_LABELS]


@router.patch("/{key}/schedule")
async def update_task_schedule(
    key: str,
    payload: TaskSchedulePatch,
    db: DbSession,
    admin: CurrentAdmin,
):
    fields = _validate_schedule_patch(key, payload)
    await ensure_task_states(db)
    state = (
        await db.execute(
            select(TaskState).where(TaskState.key == key).with_for_update()
        )
    ).scalar_one_or_none()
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

    if payload.resource_check is not None:
        state.task_config = payload.resource_check.model_dump_json()
    if payload.quality_upgrade is not None:
        state.task_config = payload.quality_upgrade.model_dump_json()
    if payload.auto_catalog is not None:
        state.task_config = json.dumps({"auto_catalog": payload.auto_catalog})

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


async def _command(
    key: str,
    command: str,
    db: DbSession,
    *,
    preserve_payload: bool = False,
) -> dict:
    if key not in TASK_LABELS:
        raise HTTPException(status_code=404, detail="此任务已合并，请使用主任务的阶段重试")
    await ensure_task_states(db)
    state = (
        await db.execute(
            select(TaskState).where(TaskState.key == key).with_for_update()
        )
    ).scalar_one_or_none()
    assert state is not None
    if command == "pause":
        state.paused = True
        state.next_run_at = None
    elif command == "resume":
        if key == "quark_cache_cleanup" and state.paused:
            raise HTTPException(
                status_code=422,
                detail="启用夸克缓存定时清理前必须明确确认会实际删除缓存副本",
            )
        state.paused = False
        state.next_run_at = task_next_run_at(state)
    elif command == "run":
        if not preserve_payload:
            state.run_payload = None
        state = await request_task_run(db, key)
    elif command == "retry":
        if not preserve_payload:
            state.run_payload = None
        state = await request_task_run(db, key, retry=True)
    elif command == "stop":
        state.run_requested = False
        state.retry_requested = False
        state.run_payload = None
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


@router.post("/{key}/stages/{stage}/retry")
async def retry_stage(key: str, stage: str, db: DbSession, admin: CurrentAdmin):
    from internal.library_maintenance import WORKFLOW_STAGES

    if stage not in WORKFLOW_STAGES.get(key, {}):
        raise HTTPException(status_code=404, detail="任务阶段不存在")
    await ensure_task_states(db)
    state = await db.get(TaskState, key)
    if state.status in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="任务正在执行，请完成或停止后再重试阶段")
    state.run_payload = json.dumps({"stage": stage})
    return await _command(key, "retry", db, preserve_payload=True)


@router.post("/{key}/run")
async def run_task(key: str, db: DbSession, admin: CurrentAdmin):
    if key == QUALITY_UPGRADE_TASK_KEY:
        await ensure_task_states(db)
        state = await db.get(TaskState, key)
        assert state is not None
        qu_cfg = parse_quality_upgrade_config(state.task_config)
        if not qu_cfg.enabled_libraries():
            raise HTTPException(status_code=422, detail="请至少开启一个需要洗版的媒体库开关后再运行")
    if key == "quark_cache_cleanup":
        await ensure_task_states(db)
        state = await db.get(TaskState, key)
        assert state is not None
        if state.status in {"queued", "running"}:
            raise HTTPException(status_code=409, detail="清理任务正在执行，请等待完成或先停止")
        state.run_payload = json.dumps(
            {"dry_run": True}, separators=(",", ":")
        )
        return await _command(key, "run", db, preserve_payload=True)
    return await _command(key, "run", db)


@router.patch("/quality_upgrade/config")
async def update_quality_upgrade_config(
    payload: QualityUpgradeConfig,
    db: DbSession,
    admin: CurrentAdmin,
):
    await ensure_task_states(db)
    state = await db.get(TaskState, QUALITY_UPGRADE_TASK_KEY)
    assert state is not None
    state.task_config = payload.model_dump_json()
    enabled_libs = payload.enabled_libraries()
    await record_audit_log(
        db,
        actor=admin.username,
        action="tasks.quality_upgrade_config_updated",
        detail={
            "enabled_libraries": enabled_libs,
            "max_items_per_run": payload.max_items_per_run,
            "cooldown_days": payload.cooldown_days,
            "use_remote_search": payload.use_remote_search,
        },
    )
    await add_event(
        db,
        level="info",
        module="tasks",
        event_type="task.quality_upgrade.config.updated",
        task_key=state.key,
        message=f"画质自动洗版配置已更新（已选 {len(enabled_libs)} 个媒体库）",
        detail=payload.model_dump(),
    )
    await db.flush()
    await db.refresh(state)
    return _serialize(state)


class CacheCleanupConfigPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["time", "after_playback", "capacity"]
    retention_hours: Literal[24, 72, 168, 720] = 72
    playback_grace_hours: int = 2
    min_free_gb: int = 500
    target_free_gb: int = 800
    max_cache_gb: int = 2500
    target_cache_gb: int = 2000
    protect_recent_hours: int = 24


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
    previous_config = _json_dict(state.task_config)
    watermark_fields = {
        "min_free_gb",
        "target_free_gb",
        "max_cache_gb",
        "target_cache_gb",
        "protect_recent_hours",
    }
    if payload.mode == "capacity" or (payload.model_fields_set & watermark_fields):
        new_config = payload.model_dump()
    else:
        new_config = {
            "mode": payload.mode,
            "retention_hours": payload.retention_hours,
            "playback_grace_hours": payload.playback_grace_hours,
        }
    state.task_config = json.dumps(new_config, separators=(",", ":"))
    if previous_config != new_config:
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
    await record_audit_log(
        db,
        actor=admin.username,
        action="tasks.cache_cleanup_confirmed",
        detail={"candidates": result.get("candidates"), "bytes": result.get("estimated_release_bytes")},
    )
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
        if state.status in {"queued", "running"}:
            raise HTTPException(status_code=409, detail="清理任务正在执行，请等待完成或先停止")
        state.run_payload = json.dumps(
            {"dry_run": True}, separators=(",", ":")
        )
        return await _command(key, "retry", db, preserve_payload=True)
    return await _command(key, "retry", db)


@router.post("/{key}/stop")
async def stop_task(key: str, db: DbSession, admin: CurrentAdmin):
    return await _command(key, "stop", db)
