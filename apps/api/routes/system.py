from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Query
from sqlalchemy import and_, distinct, or_, select

from apps.api.deps import CurrentAdmin, DbSession
from internal.config.runtime import get_effective_settings
from internal.db.models import AuditLog, SystemEvent
from internal.emby.client import EmbyClient
from internal.monitoring import TASK_DEFINITIONS, MANUAL_TASK_KEY, MANUAL_TASK_LABEL, add_event
from internal.openlist.client import OpenListClient
from internal.security.audit import record_audit_log

router = APIRouter(prefix="/system", tags=["system"])


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@router.get("/status")
async def system_status(db: DbSession, admin: CurrentAdmin):
    settings = await get_effective_settings(db)
    openlist = await OpenListClient(settings).ping()
    emby = await EmbyClient(settings).test_connection()
    lib = Path(settings.media_library_path)
    mount = Path(settings.webdav_mount_path)
    async def _safe_exists(path: Path) -> bool:
        try:
            async with asyncio.timeout(2.0):
                return await asyncio.to_thread(path.exists)
        except Exception:  # noqa: BLE001
            return False

    from internal.worker_health import worker_status
    mount_exists, lib_exists = await asyncio.gather(_safe_exists(mount), _safe_exists(lib))
    return {
        "worker": await worker_status(),
        "openlist": {"ok": openlist.ok, "message": openlist.message},
        "emby": {"ok": emby.ok, "message": emby.message},
        "rclone_mount": {"path": str(mount), "exists": mount_exists},
        "media_library": {"path": str(lib), "exists": lib_exists},
    }


@router.get("/events")
async def system_events(
    db: DbSession,
    admin: CurrentAdmin,
    limit: int = Query(100, ge=1, le=100),
    level: str | None = None,
    module: str | None = None,
    task_key: str | None = None,
    keyword: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    cursor_time: datetime | None = None,
    cursor_id: str | None = None,
):
    conditions = []
    if level:
        conditions.append(SystemEvent.level == level)
    if module:
        conditions.append(SystemEvent.module == module)
    if task_key:
        conditions.append(SystemEvent.task_key == task_key)
    if keyword:
        pattern = f"%{_escape_like(keyword)}%"
        conditions.append(
            or_(
                SystemEvent.message.ilike(pattern, escape="\\"),
                SystemEvent.detail.ilike(pattern, escape="\\"),
            )
        )
    if date_from:
        conditions.append(SystemEvent.created_at >= date_from)
    if date_to:
        conditions.append(SystemEvent.created_at <= date_to)
    if cursor_time and cursor_id:
        conditions.append(
            or_(
                SystemEvent.created_at < cursor_time,
                and_(SystemEvent.created_at == cursor_time, SystemEvent.id < cursor_id),
            )
        )
    query = select(SystemEvent)
    if conditions:
        query = query.where(*conditions)
    rows = (
        await db.execute(
            query.order_by(SystemEvent.created_at.desc(), SystemEvent.id.desc()).limit(limit + 1)
        )
    ).scalars().all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    return {
        "items": [
            {
                "id": row.id,
                "level": row.level,
                "module": row.module,
                "event_type": row.event_type,
                "task_key": row.task_key,
                "message": row.message,
                "detail": row.detail,
                "created_at": row.created_at,
            }
            for row in rows
        ],
        "next_cursor": (
            {"cursor_time": rows[-1].created_at, "cursor_id": rows[-1].id}
            if has_more and rows else None
        ),
    }


@router.get("/events/facets")
async def system_event_facets(db: DbSession, admin: CurrentAdmin):
    modules = sorted(
        row
        for row in (await db.execute(select(distinct(SystemEvent.module)))).scalars().all()
        if row
    )
    observed_tasks = {
        row
        for row in (
            await db.execute(
                select(distinct(SystemEvent.task_key)).where(SystemEvent.task_key.is_not(None))
            )
        ).scalars().all()
        if row
    }
    known_labels = {key: d.label for key, d in TASK_DEFINITIONS.items()}
    known_labels[MANUAL_TASK_KEY] = MANUAL_TASK_LABEL
    all_keys = sorted(observed_tasks | set(known_labels))
    return {
        "modules": modules,
        "tasks": [
            {"key": key, "label": known_labels.get(key, key)}
            for key in all_keys
        ],
    }


@router.get("/audit-logs")
async def list_audit_logs(
    db: DbSession,
    admin: CurrentAdmin,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    action: str | None = None,
):
    from sqlalchemy import func

    conditions = []
    if action:
        pattern = f"%{_escape_like(action.strip())}%"
        conditions.append(AuditLog.action.ilike(pattern, escape="\\"))
    total = int(
        (await db.execute(select(func.count()).select_from(AuditLog).where(*conditions))).scalar() or 0
    )
    rows = (
        await db.execute(
            select(AuditLog)
            .where(*conditions)
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()
    return {
        "items": [
            {
                "id": row.id,
                "actor": row.actor or "system",
                "action": row.action,
                "detail": row.detail,
                "created_at": row.created_at,
            }
            for row in rows
        ],
        "total": total,
        "offset": offset,
        "limit": limit,
    }


@router.post("/emby/refresh")
async def emby_refresh(db: DbSession, admin: CurrentAdmin):
    settings = await get_effective_settings(db)
    result = await EmbyClient(settings).refresh_all_configured()
    await record_audit_log(
        db,
        actor=admin.username,
        action="emby.refresh",
        detail={"ok": bool(result.get("ok"))},
    )
    await add_event(
        db,
        level="info" if result.get("ok") else "error",
        module="emby",
        event_type="emby.refresh",
        message="Emby 媒体库刷新完成" if result.get("ok") else "Emby 媒体库刷新失败",
        detail=result,
    )
    return result
