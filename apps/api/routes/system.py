from __future__ import annotations

from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Query
from sqlalchemy import and_, or_, select

from apps.api.deps import CurrentAdmin, DbSession
from internal.config.runtime import get_effective_settings
from internal.db.models import SystemEvent
from internal.emby.client import EmbyClient
from internal.monitoring import add_event
from internal.openlist.client import OpenListClient

router = APIRouter(prefix="/system", tags=["system"])


@router.get("/status")
async def system_status(db: DbSession, admin: CurrentAdmin):
    settings = await get_effective_settings(db)
    openlist = await OpenListClient(settings).ping()
    emby = await EmbyClient(settings).test_connection()
    lib = Path(settings.media_library_path)
    mount = Path(settings.webdav_mount_path)
    from internal.worker_health import worker_status
    return {
        "worker": await worker_status(),
        "openlist": {"ok": openlist.ok, "message": openlist.message},
        "emby": {"ok": emby.ok, "message": emby.message},
        "rclone_mount": {"path": str(mount), "exists": mount.exists()},
        "media_library": {"path": str(lib), "exists": lib.exists()},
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
        pattern = f"%{keyword}%"
        conditions.append(or_(SystemEvent.message.ilike(pattern), SystemEvent.detail.ilike(pattern)))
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


@router.post("/emby/refresh")
async def emby_refresh(db: DbSession, admin: CurrentAdmin):
    settings = await get_effective_settings(db)
    result = await EmbyClient(settings).refresh_all_configured()
    await add_event(
        db,
        level="info" if result.get("ok") else "error",
        module="emby",
        event_type="emby.refresh",
        message="Emby 媒体库刷新完成" if result.get("ok") else "Emby 媒体库刷新失败",
        detail=result,
    )
    return result
