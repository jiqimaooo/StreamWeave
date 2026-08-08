from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from apps.api.deps import AppSettings, CurrentAdmin, DbSession
from internal.db.models import (
    DirectedSearchJob,
    DirectedSearchJobStatus,
    DirectedSearchResult,
    DirectedSearchResultStatus,
    MediaFile,
    MediaItem,
    MediaType,
)

router = APIRouter(prefix="/directed-search", tags=["directed-search"])


class CreateJob(BaseModel):
    title: str = Field(min_length=1, max_length=512)
    media_type: MediaType
    year: int | None = Field(default=None, ge=1888, le=2200)
    media_item_id: str | None = None
    mode: str = Field(pattern="^(new|upgrade)$")


class SelectMedia(BaseModel):
    tmdb_id: str = Field(min_length=1, max_length=64)


class ResultRequest(BaseModel):
    result_id: str


class ApplyRequest(BaseModel):
    result_id: str
    confirmation_token: str


def _json(value: str | None, fallback):
    try:
        return json.loads(value) if value else fallback
    except (TypeError, ValueError):
        return fallback


def _job_payload(job: DirectedSearchJob) -> dict:
    return {
        "id": job.id,
        "title": job.title,
        "media_type": job.media_type.value,
        "year": job.year,
        "media_item_id": job.media_item_id,
        "mode": job.mode,
        "tmdb_id": job.tmdb_id,
        "status": job.status.value,
        "phase": job.phase,
        "completed": job.completed,
        "total": job.total,
        "error": job.error,
        "metadata_candidates": _json(job.metadata_candidates, []),
        "created_at": job.created_at,
        "expires_at": job.expires_at,
        "results": [
            {
                "id": row.id,
                "candidate_title": row.candidate_title,
                "source_channel": row.source_channel,
                "share_label": urlsplit(row.share_url).path.rsplit("/", 1)[-1][:8],
                "filename": row.filename,
                "relative_path": row.relative_path,
                "file_size": row.file_size,
                "parsed_specs": _json(row.parsed_specs, {}),
                "probe_status": row.probe_status,
                "probe_data": _json(row.probe_data, {}),
                "semantic_score": row.semantic_score,
                "episode_map": _json(row.episode_map, {}),
                "coverage_status": row.coverage_status,
                "status": row.status.value,
                "last_error": row.last_error,
            }
            for row in sorted(job.results, key=lambda value: (value.status == DirectedSearchResultStatus.verified, value.semantic_score, value.coverage_status == "complete", int(_json(value.parsed_specs, {}).get("sort_score") or 0), value.file_size or 0), reverse=True)[:20]
        ],
    }


@router.post("/jobs")
async def create_job(payload: CreateJob, db: DbSession, admin: CurrentAdmin):
    if payload.media_type not in {MediaType.movie, MediaType.tv, MediaType.anime}:
        raise HTTPException(status_code=422, detail="定向搜索仅支持电影、电视剧和动漫")
    if payload.mode == "upgrade" and not payload.media_item_id:
        raise HTTPException(status_code=422, detail="升级现有资源必须选择媒体条目")
    if payload.media_item_id and await db.get(MediaItem, payload.media_item_id) is None:
        raise HTTPException(status_code=404, detail="媒体条目不存在")
    now = datetime.now(timezone.utc)
    job = DirectedSearchJob(title=payload.title.strip(), media_type=payload.media_type, year=payload.year, media_item_id=payload.media_item_id, mode=payload.mode, status=DirectedSearchJobStatus.queued, phase="排队等待", expires_at=now + timedelta(hours=24), results=[])
    if payload.media_item_id:
        item = await db.get(MediaItem, payload.media_item_id)
        if item:
            job.title = item.title
            job.year = item.year
            job.media_type = item.media_type
            job.tmdb_id = item.tmdb_id
    db.add(job)
    await db.flush()
    return _job_payload(job)


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, db: DbSession, admin: CurrentAdmin):
    job = (await db.execute(select(DirectedSearchJob).where(DirectedSearchJob.id == job_id).options(selectinload(DirectedSearchJob.results)))).scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="定向搜索任务不存在")
    return _job_payload(job)


@router.post("/jobs/{job_id}/select-media")
async def select_media(job_id: str, payload: SelectMedia, db: DbSession, admin: CurrentAdmin):
    job = await db.get(DirectedSearchJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="定向搜索任务不存在")
    if not any(str(row.get("id")) == payload.tmdb_id for row in _json(job.metadata_candidates, [])):
        raise HTTPException(status_code=422, detail="请选择任务返回的媒体条目")
    job.tmdb_id = payload.tmdb_id
    selected = next(row for row in _json(job.metadata_candidates, []) if str(row.get("id")) == payload.tmdb_id)
    if selected.get("anilist_id"):
        job.anilist_id = str(selected["anilist_id"])
    job.status = DirectedSearchJobStatus.queued
    job.phase = "排队等待搜索"
    job.completed = 0
    job.total = 0
    job.error = None
    return {"ok": True}


@router.post("/jobs/{job_id}/results/{result_id}/probe")
async def probe_result(job_id: str, result_id: str, db: DbSession, settings: AppSettings, admin: CurrentAdmin):
    from adapters.quark.base import Source
    from adapters.quark.direct import DirectQuarkAdapter
    from adapters.quark.factory import get_quark_adapter
    result = await db.get(DirectedSearchResult, result_id)
    if not result or result.job_id != job_id:
        raise HTTPException(status_code=404, detail="搜索结果不存在")
    adapter = get_quark_adapter(settings)
    if not isinstance(adapter, DirectQuarkAdapter):
        result.probe_status = "unconfirmed"
        result.probe_data = json.dumps({"message": "当前夸克适配器未返回精确媒体参数"}, ensure_ascii=False)
    else:
        try:
            data = await adapter.probe_share_video(Source(share_url=result.share_url, share_file_id=result.share_file_id, share_parent_id=result.share_parent_id, filename=result.filename))
            confirmed = bool(data.get("width") or data.get("height") or data.get("codec") or data.get("duration"))
            result.probe_status = "verified" if confirmed else "unconfirmed"
            if confirmed:
                specs = _json(result.parsed_specs, {})
                height = int(data.get("height") or 0)
                if height:
                    specs["resolution"] = "2160p / 4K" if height >= 2000 else "1440p" if height >= 1400 else "1080p" if height >= 1000 else "720p" if height >= 700 else "480p"
                if data.get("codec"):
                    specs["codec"] = data["codec"]
                specs["confidence"] = "夸克文件元信息"
                result.parsed_specs = json.dumps(specs, ensure_ascii=False)
            if not confirmed:
                data["message"] = "夸克分享接口未返回可确认的媒体参数，已保留文件名推断结果"
            result.probe_data = json.dumps(data, ensure_ascii=False)
        except Exception as exc:
            result.probe_status = "failed"
            result.probe_data = json.dumps({"message": f"探测失败：{str(exc)[:300]}"}, ensure_ascii=False)
    return {"probe_status": result.probe_status, "probe_data": _json(result.probe_data, {})}


@router.post("/jobs/{job_id}/apply-preview")
async def apply_preview(job_id: str, payload: ResultRequest, db: DbSession, admin: CurrentAdmin):
    job = await db.get(DirectedSearchJob, job_id)
    result = await db.get(DirectedSearchResult, payload.result_id)
    if not job or not result or result.job_id != job_id:
        raise HTTPException(status_code=404, detail="搜索结果不存在")
    if result.status not in {DirectedSearchResultStatus.verified, DirectedSearchResultStatus.applied} or result.coverage_status != "complete":
        raise HTTPException(status_code=409, detail="候选未通过完整性校验，不能应用")
    current = None
    if job.media_item_id:
        row = (await db.execute(select(MediaFile).where(MediaFile.media_item_id == job.media_item_id).order_by(MediaFile.created_at).limit(1))).scalar_one_or_none()
        if row:
            current = {"filename": row.filename, "file_size": row.file_size, "resolution": row.resolution, "hdr": row.hdr_type, "codec": row.codec}
    token = secrets.token_urlsafe(24)
    job.confirmation_token = token
    job.selected_result_id = result.id
    return {"confirmation_token": token, "current": current, "selected": {"filename": result.filename, "file_size": result.file_size, "specs": _json(result.parsed_specs, {})}, "old_source_retained": True, "personal_copy_invalidated": bool(job.media_item_id), "emby_refresh": "仅刷新受影响条目", "coverage_status": result.coverage_status}


@router.post("/jobs/{job_id}/apply")
async def apply_result(job_id: str, payload: ApplyRequest, db: DbSession, settings: AppSettings, admin: CurrentAdmin):
    from internal.discovery.directed_search import apply_directed_search
    await db.commit()
    try:
        return await apply_directed_search(job_id, payload.result_id, payload.confirmation_token, settings)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, db: DbSession, admin: CurrentAdmin):
    job = await db.get(DirectedSearchJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="定向搜索任务不存在")
    if job.status in {DirectedSearchJobStatus.success, DirectedSearchJobStatus.failed, DirectedSearchJobStatus.expired}:
        raise HTTPException(status_code=409, detail="任务已经结束")
    job.status = DirectedSearchJobStatus.cancelled
    job.phase = "已取消"
    return {"ok": True}
