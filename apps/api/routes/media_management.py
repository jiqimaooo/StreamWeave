from __future__ import annotations

import json
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import exists, func, not_, or_, select
from sqlalchemy.orm import selectinload

from apps.api.deps import AppSettings, CurrentAdmin, DbSession
from internal.catalog.correction import (
    CorrectionConflict, confirm_correction, confirm_directory, json_object,
    load_item, preview_correction, preview_directory, publication_info, republish_item,
)
from internal.db.models import ItemStatus, MediaFile, MediaItem, MediaSource, MediaType, ResourceRejection, SourceStatus
from internal.failures.registry import FailureRegistry
from internal.generator.catalog_generator import PublishPathConflict
from internal.generator.publication import publication_io
from internal.security.audit import record_audit_log

router = APIRouter(prefix="/media", tags=["media management"])


class CorrectionPreview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_ids: list[str] = Field(min_length=1, max_length=1000)
    reason: str = Field(min_length=1, max_length=2000)


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=1, max_length=100_000)
    confirm: StrictBool


def _identity(item):
    return {"id": item.id, "title": item.title, "original_title": item.original_title,
            "year": item.year, "media_type": item.media_type.value, "tmdb_id": item.tmdb_id,
            "status": item.status.value, "poster_path": item.poster_path,
            "publication_pending": bool(json_object(item.extra_meta).get("publication_pending"))}


async def _run(operation):
    try:
        return await operation
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (CorrectionConflict, PublishPathConflict) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/items")
async def list_items(
    db: DbSession,
    admin: CurrentAdmin,
    query: str = "",
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    status: Literal["all", "active", "invalid", "unmatched"] = "all",
    media_type: Literal["all", "movie", "tv", "anime", "documentary"] = "all",
    health: Literal["all", "warning", "no_source", "pending_pub"] = "all",
    sort: Literal["updated_desc", "created_desc", "year_desc", "title_asc"] = "updated_desc",
):
    conditions = []
    if query.strip():
        escaped = query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        conditions.append(
            or_(
                MediaItem.title.ilike(pattern, escape="\\"),
                MediaItem.original_title.ilike(pattern, escape="\\"),
                MediaItem.tmdb_id == query.strip(),
            )
        )
    if status != "all":
        conditions.append(MediaItem.status == ItemStatus(status))
    if media_type != "all":
        conditions.append(MediaItem.media_type == MediaType(media_type))
    if health == "warning":
        conditions.append(
            exists(
                select(MediaFile.id).where(
                    MediaFile.media_item_id == MediaItem.id,
                    MediaFile.status == ItemStatus.active,
                    MediaFile.health_status.in_(["warning", "error", "unhealthy"]),
                )
            )
        )
    elif health == "no_source":
        conditions.append(
            not_(
                exists(
                    select(MediaSource.id)
                    .join(MediaFile, MediaSource.media_file_id == MediaFile.id)
                    .where(
                        MediaFile.media_item_id == MediaItem.id,
                        MediaFile.status == ItemStatus.active,
                        MediaSource.status == SourceStatus.available,
                        MediaSource.share_file_id.is_not(None),
                        MediaSource.share_file_id != "",
                    )
                )
            )
        )
    elif health == "pending_pub":
        conditions.append(MediaItem.extra_meta.like('%"publication_pending": true%'))

    order_map = {
        "updated_desc": (MediaItem.updated_at.desc(), MediaItem.id),
        "created_desc": (MediaItem.created_at.desc(), MediaItem.id),
        "year_desc": (MediaItem.year.desc().nulls_last(), MediaItem.updated_at.desc(), MediaItem.id),
        "title_asc": (MediaItem.title.asc(), MediaItem.id),
    }
    total = int((await db.execute(select(func.count()).select_from(MediaItem).where(*conditions))).scalar() or 0)
    items = list((await db.execute(select(MediaItem).where(*conditions).order_by(
        *order_map[sort]).offset(offset).limit(limit))).scalars())
    ids = [item.id for item in items]
    files: dict[str, int] = {}
    sources: dict[str, int] = {}
    warnings: dict[str, int] = {}
    resolutions: dict[str, str] = {}
    if ids:
        files = dict((await db.execute(select(MediaFile.media_item_id, func.count()).where(
            MediaFile.media_item_id.in_(ids)).group_by(MediaFile.media_item_id))).all())
        sources = dict((await db.execute(select(MediaFile.media_item_id, func.count()).join(
            MediaSource, MediaSource.media_file_id == MediaFile.id).where(
            MediaFile.media_item_id.in_(ids), MediaFile.status == ItemStatus.active,
            MediaSource.status == SourceStatus.available, MediaSource.share_file_id.is_not(None),
            MediaSource.share_file_id != "").group_by(MediaFile.media_item_id))).all())
        warnings = dict((await db.execute(select(MediaFile.media_item_id, func.count()).where(
            MediaFile.media_item_id.in_(ids), MediaFile.status == ItemStatus.active,
            MediaFile.health_status.in_(["warning", "error", "unhealthy"]),
        ).group_by(MediaFile.media_item_id))).all())
        res_rows = (await db.execute(select(MediaFile.media_item_id, MediaFile.resolution).where(
            MediaFile.media_item_id.in_(ids),
            MediaFile.status == ItemStatus.active,
            MediaFile.resolution.is_not(None),
            MediaFile.resolution != "",
        ))).all()
        rank = {"2160p": 4, "4k": 4, "1440p": 3, "1080p": 2, "720p": 1}
        for item_id, res in res_rows:
            cur = resolutions.get(item_id)
            score = next((v for k, v in rank.items() if k in str(res).lower()), 0)
            cur_score = next((v for k, v in rank.items() if k in str(cur or "").lower()), -1) if cur else -1
            if score > cur_score:
                resolutions[item_id] = str(res)
    return {
        "items": [
            {
                **_identity(item),
                "file_count": files.get(item.id, 0),
                "available_source_count": sources.get(item.id, 0),
                "warning_file_count": warnings.get(item.id, 0),
                "resolution": resolutions.get(item.id),
            }
            for item in items
        ],
        "total": total,
        "offset": offset,
        "limit": limit,
    }


@router.get("/items/{item_id}")
async def detail(item_id: str, db: DbSession, settings: AppSettings, admin: CurrentAdmin):
    item = await _run(load_item(db, item_id))
    rejections = list((await db.execute(select(ResourceRejection).where(
        ResourceRejection.media_type == item.media_type, ResourceRejection.tmdb_id == item.tmdb_id
    ).order_by(ResourceRejection.created_at.desc()))).scalars())
    files = []
    for row in sorted(item.files, key=lambda value: (
        value.episode.season_number if value.episode else 0,
        value.episode.episode_number if value.episode else 0, value.id,
    )):
        episode = row.episode
        files.append({
            "id": row.id, "filename": row.filename, "file_size": row.file_size,
            "resolution": row.resolution, "codec": row.codec, "hdr_type": row.hdr_type,
            "status": row.status.value, "logical_path": row.logical_path,
            "health_status": row.health_status, "health_detail": json_object(row.health_detail),
            "health_checked_at": row.health_checked_at,
            "episode": ({"id": episode.id, "season_number": episode.season_number,
                         "episode_number": episode.episode_number, "title": episode.title} if episode else None),
            "sources": [{"id": source.id, "provider": source.provider, "share_url": source.share_url,
                         "share_file_id": source.share_file_id, "status": source.status.value,
                         "priority": source.priority, "source_channel": source.source_channel}
                        for source in sorted(row.sources, key=lambda value: (value.priority, value.id))],
            "copies": [{"id": copy.id, "status": copy.status.value} for copy in row.copies],
        })
    return {**_identity(item), "overview": item.overview, "files": files,
            "publication": await publication_info(db, settings, item),
            "rejections": [{"share_url": row.share_url, "reason": row.reason,
                            "created_at": row.created_at} for row in rejections]}


def _conflict_candidate_ids(settings):
    registry = FailureRegistry(settings)
    result = []
    for path in registry._category_dir("generate").glob("*.json"):
        if len(result) >= 500:
            break
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        item_id = (value.get("detail") or {}).get("media_item_id")
        if item_id:
            result.append(item_id)
    return list(dict.fromkeys(result))


@router.get("/conflicts")
async def conflicts(db: DbSession, settings: AppSettings, admin: CurrentAdmin):
    ids = await publication_io(_conflict_candidate_ids, settings)
    if not ids:
        return {"items": [], "truncated": False}
    loaded = (
        await db.execute(
            select(MediaItem)
            .where(MediaItem.id.in_(ids))
            .options(
                selectinload(MediaItem.files).selectinload(MediaFile.sources),
                selectinload(MediaItem.files).selectinload(MediaFile.copies),
                selectinload(MediaItem.files).selectinload(MediaFile.episode),
            )
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    by_id = {row.id: row for row in loaded}
    result = []
    for item_id in ids:
        item = by_id.get(item_id)
        if item is None:
            continue
        info = await publication_info(db, settings, item)
        if info["conflict"]:
            result.append({"media_item_id": item.id, "title": item.title, "path": info["path"], **info["conflict"]})
    return {"items": result, "truncated": len(ids) >= 500}


@router.post("/items/{item_id}/correction/preview")
async def correction_preview(item_id: str, payload: CorrectionPreview,
                             db: DbSession, settings: AppSettings, admin: CurrentAdmin):
    reason = payload.reason.strip()
    if not reason:
        raise HTTPException(status_code=422, detail="请填写纠错原因")
    return await _run(preview_correction(db, settings, item_id, payload.source_ids, reason))


@router.post("/items/{item_id}/correction/confirm")
async def correction_confirm(item_id: str, payload: Confirmation,
                             db: DbSession, settings: AppSettings, admin: CurrentAdmin):
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="请明确确认预览中的纠错范围")
    outcome = await _run(confirm_correction(db, settings, item_id, payload.token))
    await record_audit_log(
        db,
        actor=admin.username,
        action="media.correction_confirmed",
        detail={"media_item_id": item_id, "status": outcome.get("status")},
    )
    return outcome


@router.post("/items/{item_id}/directory/preview")
async def directory_preview(item_id: str, db: DbSession, settings: AppSettings, admin: CurrentAdmin):
    return await _run(preview_directory(db, settings, item_id))


@router.post("/items/{item_id}/directory/confirm")
async def directory_confirm(item_id: str, payload: Confirmation,
                            db: DbSession, settings: AppSettings, admin: CurrentAdmin):
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="请明确确认预览中的目录处理方式")
    outcome = await _run(confirm_directory(db, settings, item_id, payload.token))
    await record_audit_log(
        db,
        actor=admin.username,
        action="media.directory_separated",
        detail={"media_item_id": item_id, "status": outcome.get("status")},
    )
    return outcome


@router.post("/items/{item_id}/republish")
async def republish(item_id: str, db: DbSession, settings: AppSettings, admin: CurrentAdmin):
    return await _run(republish_item(db, settings, item_id))
