from __future__ import annotations

import json
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import func, or_, select

from apps.api.deps import AppSettings, CurrentAdmin, DbSession
from internal.catalog.correction import (
    CorrectionConflict, confirm_correction, confirm_directory, json_object,
    load_item, preview_correction, preview_directory, publication_info, republish_item,
)
from internal.db.models import ItemStatus, MediaFile, MediaItem, MediaSource, ResourceRejection, SourceStatus
from internal.failures.registry import FailureRegistry
from internal.generator.catalog_generator import PublishPathConflict
from internal.generator.publication import publication_io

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
async def list_items(db: DbSession, admin: CurrentAdmin, query: str = "",
                     offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
                     status: Literal["all", "active", "invalid", "unmatched"] = "all"):
    conditions = []
    if query.strip():
        pattern = f"%{query.strip()}%"
        conditions.append(or_(MediaItem.title.ilike(pattern), MediaItem.original_title.ilike(pattern),
                              MediaItem.tmdb_id == query.strip()))
    if status != "all":
        conditions.append(MediaItem.status == ItemStatus(status))
    total = int((await db.execute(select(func.count()).select_from(MediaItem).where(*conditions))).scalar() or 0)
    items = list((await db.execute(select(MediaItem).where(*conditions).order_by(
        MediaItem.updated_at.desc(), MediaItem.id).offset(offset).limit(limit))).scalars())
    ids = [item.id for item in items]
    files = dict((await db.execute(select(MediaFile.media_item_id, func.count()).where(
        MediaFile.media_item_id.in_(ids)).group_by(MediaFile.media_item_id))).all())
    sources = dict((await db.execute(select(MediaFile.media_item_id, func.count()).join(
        MediaSource, MediaSource.media_file_id == MediaFile.id).where(
        MediaFile.media_item_id.in_(ids), MediaFile.status == ItemStatus.active,
        MediaSource.status == SourceStatus.available, MediaSource.share_file_id.is_not(None),
        MediaSource.share_file_id != "").group_by(MediaFile.media_item_id))).all())
    return {"items": [{**_identity(item), "file_count": files.get(item.id, 0),
                       "available_source_count": sources.get(item.id, 0)} for item in items],
            "total": total, "offset": offset, "limit": limit}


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
    result = []
    for item_id in ids:
        try:
            item = await load_item(db, item_id)
        except LookupError:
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
    return await _run(confirm_correction(db, settings, item_id, payload.token))


@router.post("/items/{item_id}/directory/preview")
async def directory_preview(item_id: str, db: DbSession, settings: AppSettings, admin: CurrentAdmin):
    return await _run(preview_directory(db, settings, item_id))


@router.post("/items/{item_id}/directory/confirm")
async def directory_confirm(item_id: str, payload: Confirmation,
                            db: DbSession, settings: AppSettings, admin: CurrentAdmin):
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="请明确确认预览中的目录处理方式")
    return await _run(confirm_directory(db, settings, item_id, payload.token))


@router.post("/items/{item_id}/republish")
async def republish(item_id: str, db: DbSession, settings: AppSettings, admin: CurrentAdmin):
    return await _run(republish_item(db, settings, item_id))
