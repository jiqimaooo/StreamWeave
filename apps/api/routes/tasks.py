from __future__ import annotations

from fastapi import APIRouter, HTTPException
from datetime import datetime, timezone

from sqlalchemy import func, or_, select

from apps.api.deps import CurrentAdmin, DbSession
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    MediaSource,
    SourceStatus,
    TaskState,
)
from internal.monitoring import TASK_LABELS, add_event, ensure_task_states

router = APIRouter(prefix="/tasks", tags=["tasks"])


def _serialize(row: TaskState, catalog: dict | None = None) -> dict:
    return {
        "key": row.key,
        "label": row.label,
        "status": "paused" if row.paused else row.status,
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


async def _command(key: str, command: str, db: DbSession) -> dict:
    if key not in TASK_LABELS:
        raise HTTPException(status_code=404, detail="计划任务不存在")
    await ensure_task_states(db)
    state = await db.get(TaskState, key)
    assert state is not None
    if command == "pause":
        state.paused = True
    elif command == "resume":
        state.paused = False
    elif command == "run":
        state.paused = False
        state.run_requested = True
    elif command == "retry":
        state.paused = False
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
