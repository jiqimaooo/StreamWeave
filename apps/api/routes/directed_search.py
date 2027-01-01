from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.orm import selectinload

from apps.api.deps import AppSettings, CurrentAdmin, DbSession
from internal.common.logging import redact_text, safe_dict
from internal.db.models import (
    DirectedSearchJob,
    DirectedSearchApplication,
    DirectedSearchJobStatus,
    DirectedSearchResult,
    DirectedSearchResultStatus,
    ItemStatus,
    MediaEpisode,
    MediaFile,
    MediaItem,
    MediaType,
)
from internal.discovery.directed_search import (
    combine_result_coverage,
    recommend_result_combination,
)
from internal.discovery.directed_application import (
    ApplicationDeferred, abandon_application, application_payload, latest_application, retry_application,
)
from internal.common.leases import LeaseUnavailable
from internal.discovery.media_quality import video_quality_rank

router = APIRouter(prefix="/directed-search", tags=["directed-search"])


class CreateJob(BaseModel):
    title: str = Field(min_length=1, max_length=512)
    # 省略时自动识别：并行检索电影/剧集/动漫候选，由用户确认条目时定型。
    media_type: MediaType | None = None
    year: int | None = Field(default=None, ge=1888, le=2200)
    media_item_id: str | None = None
    # 省略时自动判定：确认候选后命中媒体库现有条目即按升级处理，否则新增。
    mode: str = Field(default="new", pattern="^(new|upgrade)$")
    scope: str = Field(default="item", pattern="^(item|episode)$")
    target_episode_id: str | None = Field(default=None, max_length=64)


class SelectMedia(BaseModel):
    tmdb_id: str = Field(min_length=1, max_length=64)
    # TMDB 电影与剧集 ID 是两套命名空间，自动识别的候选需按类型消歧。
    media_type: MediaType | None = None


class ResultRequest(BaseModel):
    result_id: str | None = None
    result_ids: list[str] = Field(default_factory=list, max_length=16)
    allow_partial: bool = False


class ApplyRequest(BaseModel):
    result_id: str | None = None
    result_ids: list[str] = Field(default_factory=list, max_length=16)
    confirmation_token: str
    allow_partial: bool = False


def _json(value: str | None, fallback):
    try:
        return json.loads(value) if value else fallback
    except (TypeError, ValueError):
        return fallback


def _episode_map_total_size(value: str | None) -> int:
    return sum(
        int(video.get("size") or 0)
        for video in _json(value, {}).values()
        if isinstance(video, dict)
    )


def _job_payload(job: DirectedSearchJob, application=None) -> dict:
    results = sorted(
        job.results,
        key=lambda value: (
            value.coverage_status == "complete",
            float(_json(value.coverage_detail, {}).get("coverage_percent") or 0),
            int(_json(value.coverage_detail, {}).get("found_total") or 0),
            value.status == DirectedSearchResultStatus.verified,
            video_quality_rank({"filename": value.filename, "relative_path": value.relative_path, "size": value.file_size}),
            value.semantic_score,
        ),
        reverse=True,
    )[:20]
    return {
        "id": job.id,
        "title": job.title,
        "media_type": job.media_type.value if job.media_type else None,
        "year": job.year,
        "media_item_id": job.media_item_id,
        "mode": job.mode,
        "scope": job.scope,
        "target_episode_id": job.target_episode_id,
        "tmdb_id": job.tmdb_id,
        "status": job.status.value,
        "phase": job.phase,
        "completed": job.completed,
        "total": job.total,
        "error": job.error,
        "metadata_candidates": _json(job.metadata_candidates, []),
        "created_at": job.created_at,
        "expires_at": job.expires_at,
        "updated_at": job.updated_at,
        "application": application_payload(application) if application else None,
        "results": [
            {
                "id": row.id,
                "candidate_title": row.candidate_title,
                "source_channel": row.source_channel,
                "share_label": urlsplit(row.share_url).path.rsplit("/", 1)[-1][:8],
                "filename": row.filename,
                "relative_path": row.relative_path,
                "file_size": row.file_size,
                "total_file_size": _episode_map_total_size(row.episode_map)
                or row.file_size,
                "parsed_specs": _json(row.parsed_specs, {}),
                "probe_status": row.probe_status,
                "probe_data": _json(row.probe_data, {}),
                "semantic_score": row.semantic_score,
                "episode_map": _json(row.episode_map, {}),
                "coverage_status": row.coverage_status,
                "coverage_detail": _json(row.coverage_detail, {}),
                "status": row.status.value,
                "last_error": row.last_error,
            }
            for row in results
        ],
        "recommended_combination": recommend_result_combination(job.results),
    }


def _job_summary(job: DirectedSearchJob, application=None) -> dict:
    """Return the small subset needed by the search-history dropdown."""
    return {
        "id": job.id,
        "title": job.title,
        "media_type": job.media_type.value if job.media_type else None,
        "year": job.year,
        "scope": job.scope,
        "status": job.status.value,
        "phase": job.phase,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
        "expires_at": job.expires_at,
        "application": application_payload(application) if application else None,
    }


def _selection_ids(payload: ResultRequest | ApplyRequest) -> list[str]:
    values = [*(payload.result_ids or []), *([payload.result_id] if payload.result_id else [])]
    result_ids = list(dict.fromkeys(values))
    if not result_ids:
        raise HTTPException(status_code=422, detail="请选择至少一个搜索结果")
    return result_ids


async def _selected_results(
    db: DbSession, job_id: str, result_ids: list[str]
) -> list[DirectedSearchResult]:
    rows = list(
        (
            await db.execute(
                select(DirectedSearchResult).where(
                    DirectedSearchResult.job_id == job_id,
                    DirectedSearchResult.id.in_(result_ids),
                )
            )
        ).scalars()
    )
    by_id = {row.id: row for row in rows}
    if len(by_id) != len(result_ids):
        raise HTTPException(status_code=404, detail="搜索结果不存在")
    return [by_id[result_id] for result_id in result_ids]


@router.post("/jobs")
async def create_job(payload: CreateJob, db: DbSession, admin: CurrentAdmin):
    if payload.media_type is not None and payload.media_type not in {MediaType.movie, MediaType.tv, MediaType.anime}:
        raise HTTPException(status_code=422, detail="定向搜索仅支持电影、电视剧和动漫")
    if payload.mode == "upgrade" and not payload.media_item_id:
        raise HTTPException(status_code=422, detail="升级现有资源必须选择媒体条目")
    if payload.media_item_id and await db.get(MediaItem, payload.media_item_id) is None:
        raise HTTPException(status_code=404, detail="媒体条目不存在")
    if payload.scope == "episode" and not payload.target_episode_id:
        raise HTTPException(status_code=422, detail="单集搜索必须选择目标集")
    if payload.scope == "item" and payload.target_episode_id:
        raise HTTPException(status_code=422, detail="整部搜索不能携带目标集")
    now = datetime.now(timezone.utc)
    job = DirectedSearchJob(title=payload.title.strip(), media_type=payload.media_type, year=payload.year, media_item_id=payload.media_item_id, mode=payload.mode, scope=payload.scope, target_episode_id=payload.target_episode_id, status=DirectedSearchJobStatus.queued, phase="排队等待", expires_at=now + timedelta(hours=24), results=[])
    if payload.scope == "episode":
        selected = (
            await db.execute(
                select(MediaEpisode, MediaItem)
                .join(MediaItem, MediaEpisode.media_item_id == MediaItem.id)
                .where(MediaEpisode.id == payload.target_episode_id)
            )
        ).one_or_none()
        if selected is None:
            raise HTTPException(status_code=404, detail="目标剧集不存在")
        episode, item = selected
        if payload.media_item_id and payload.media_item_id != item.id:
            raise HTTPException(status_code=422, detail="目标剧集与所选媒体条目不匹配")
        if item.media_type not in {MediaType.tv, MediaType.anime}:
            raise HTTPException(status_code=409, detail="只有电视剧和动漫支持单集替换")
        job.title = item.title
        job.year = item.year
        job.media_type = item.media_type
        job.tmdb_id = item.tmdb_id
        job.media_item_id = item.id
        job.mode = "upgrade"
        job.phase = f"排队等待 · S{episode.season_number:02d}E{episode.episode_number:02d}"
    elif payload.media_item_id:
        item = await db.get(MediaItem, payload.media_item_id)
        if item:
            job.title = item.title
            job.year = item.year
            job.media_type = item.media_type
            job.tmdb_id = item.tmdb_id
    db.add(job)
    await db.flush()
    return _job_payload(job)


@router.get("/jobs")
async def list_jobs(
    db: DbSession,
    admin: CurrentAdmin,
    limit: int = 30,
):
    rows = list(
        (
            await db.execute(
                select(DirectedSearchJob)
                .order_by(DirectedSearchJob.created_at.desc())
                .limit(max(1, min(limit, 100)))
            )
        ).scalars()
    )
    applications = list((await db.scalars(select(DirectedSearchApplication).where(
        DirectedSearchApplication.job_id.in_([row.id for row in rows])
    ).order_by(DirectedSearchApplication.created_at, DirectedSearchApplication.id))).all())
    latest = {row.job_id: row for row in applications}
    return {"items": [_job_summary(row, latest.get(row.id)) for row in rows]}


@router.delete("/jobs/history")
async def clear_job_history(db: DbSession, admin: CurrentAdmin):
    terminal = {
        DirectedSearchJobStatus.success,
        DirectedSearchJobStatus.partial,
        DirectedSearchJobStatus.failed,
        DirectedSearchJobStatus.cancelled,
        DirectedSearchJobStatus.interrupted,
        DirectedSearchJobStatus.expired,
    }
    ids = list(
        (
            await db.execute(
                select(DirectedSearchJob.id).where(DirectedSearchJob.status.in_(terminal))
                .with_for_update()
            )
        ).scalars()
    )
    if ids:
        protected = set((await db.scalars(select(DirectedSearchApplication.job_id).where(
            DirectedSearchApplication.job_id.in_(ids),
            DirectedSearchApplication.active_key.is_not(None),
        ))).all())
        ids = [job_id for job_id in ids if job_id not in protected]
    if ids:
        await db.execute(delete(DirectedSearchApplication).where(
            DirectedSearchApplication.job_id.in_(ids)
        ))
        await db.execute(
            delete(DirectedSearchResult).where(DirectedSearchResult.job_id.in_(ids))
        )
        await db.execute(delete(DirectedSearchJob).where(DirectedSearchJob.id.in_(ids)))
    active = int(
        await db.scalar(
            select(func.count())
            .select_from(DirectedSearchJob)
        )
        or 0
    )
    return {"deleted": len(ids), "active_retained": active}


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, db: DbSession, admin: CurrentAdmin):
    job = (await db.execute(select(DirectedSearchJob).where(DirectedSearchJob.id == job_id).options(selectinload(DirectedSearchJob.results)))).scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="定向搜索任务不存在")
    return _job_payload(job, await latest_application(db, job.id))


@router.post("/jobs/{job_id}/select-media")
async def select_media(job_id: str, payload: SelectMedia, db: DbSession, admin: CurrentAdmin):
    job = await db.scalar(select(DirectedSearchJob).where(
        DirectedSearchJob.id == job_id
    ).with_for_update())
    if not job:
        raise HTTPException(status_code=404, detail="定向搜索任务不存在")
    if job.status != DirectedSearchJobStatus.success or job.tmdb_id:
        raise HTTPException(status_code=409, detail="当前任务不能重新选择媒体条目，请新建搜索")
    candidates = _json(job.metadata_candidates, [])
    selected = next(
        (
            row
            for row in candidates
            if str(row.get("id")) == payload.tmdb_id
            and (
                payload.media_type is None
                or row.get("media_type") in {None, payload.media_type.value}
            )
        ),
        None,
    )
    if selected is None:
        raise HTTPException(status_code=422, detail="请选择任务返回的媒体条目")
    if job.media_type is None:
        candidate_type = selected.get("media_type")
        if candidate_type not in {MediaType.movie.value, MediaType.tv.value, MediaType.anime.value}:
            raise HTTPException(status_code=422, detail="候选缺少类型信息，请重新发起搜索")
        job.media_type = MediaType(candidate_type)
    job.tmdb_id = payload.tmdb_id
    selected_title = str(selected.get("title") or selected.get("name") or "").strip()
    if selected_title:
        job.title = selected_title[:512]
    if selected.get("year") and not job.year:
        try:
            job.year = int(selected["year"])
        except (TypeError, ValueError):
            pass
    if selected.get("anilist_id"):
        job.anilist_id = str(selected["anilist_id"])
    if not job.media_item_id:
        # 自动判定新增/升级：媒体库已有同一 TMDB 条目则绑定为升级。
        # TMDB 电影与剧集 ID 是两套命名空间，只在同"档"内匹配
        # （电影对电影；剧集/动漫互通，以媒体库现有分类为准）。
        rows = (
            await db.execute(select(MediaItem).where(MediaItem.tmdb_id == payload.tmdb_id))
        ).scalars().all()
        candidate_is_movie = job.media_type == MediaType.movie
        existing = next(
            (
                row
                for row in rows
                if (row.media_type == MediaType.movie) == candidate_is_movie
            ),
            None,
        )
        if existing:
            job.media_item_id = existing.id
            # 纪录片分类无法区分电影/剧集命名空间，保持候选类型以免详情拉取走错接口
            if existing.media_type in {MediaType.movie, MediaType.tv, MediaType.anime}:
                job.media_type = existing.media_type
            job.mode = "upgrade"
            if existing.year and not job.year:
                job.year = existing.year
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
    from internal.config.settings import get_settings
    if settings is None:
        settings = get_settings()
    result = await db.get(DirectedSearchResult, result_id)
    if not result or result.job_id != job_id:
        raise HTTPException(status_code=404, detail="搜索结果不存在")
    if settings.quark_adapter_mode != "direct":
        result.probe_status = "unconfirmed"
        result.probe_data = json.dumps({"message": "当前夸克适配器未返回精确媒体参数"}, ensure_ascii=False)
    else:
        adapter = DirectQuarkAdapter(settings, authenticated=False)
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
            result.probe_data = json.dumps(safe_dict(data), ensure_ascii=False)
        except Exception as exc:
            result.probe_status = "failed"
            result.probe_data = json.dumps({"message": f"探测失败：{redact_text(str(exc))[:300]}"}, ensure_ascii=False)
        finally:
            await adapter.aclose()
    return {"probe_status": result.probe_status, "probe_data": _json(result.probe_data, {})}


@router.post("/jobs/{job_id}/apply-preview")
async def apply_preview(job_id: str, payload: ResultRequest, db: DbSession, admin: CurrentAdmin):
    job = await db.scalar(select(DirectedSearchJob).where(
        DirectedSearchJob.id == job_id
    ).with_for_update())
    if not job:
        raise HTTPException(status_code=404, detail="定向搜索任务不存在")
    result_ids = _selection_ids(payload)
    if job.status not in {DirectedSearchJobStatus.success, DirectedSearchJobStatus.partial}:
        raise HTTPException(status_code=409, detail="只有已完成且未取消的搜索可以应用")
    if job.expires_at.replace(tzinfo=timezone.utc) <= datetime.now(timezone.utc):
        raise HTTPException(status_code=409, detail="搜索结果已经过期，请重新搜索")
    pending = await db.scalar(select(DirectedSearchApplication.id).where(
        DirectedSearchApplication.job_id == job_id,
        DirectedSearchApplication.active_key.is_not(None),
    ))
    if pending:
        raise HTTPException(status_code=409, detail="已有未完成的资源应用，请先完成或重试原任务")
    if job.scope == "episode" and len(result_ids) != 1:
        raise HTTPException(status_code=409, detail="单集替换只能选择一个候选")
    results = await _selected_results(db, job_id, result_ids)
    if any(result.status == DirectedSearchResultStatus.invalid for result in results):
        raise HTTPException(status_code=409, detail="候选未通过完整性校验，不能应用")
    if len(results) == 1:
        result = results[0]
        coverage = _json(result.coverage_detail, {})
        complete = (
            result.status
            in {DirectedSearchResultStatus.verified, DirectedSearchResultStatus.applied}
            and result.coverage_status == "complete"
        )
        selected_filename = result.filename
        selected_size = (
            result.file_size
            if job.scope == "episode" or job.media_type == MediaType.movie
            else _episode_map_total_size(result.episode_map)
            or result.file_size
        )
        selected_specs = _json(result.parsed_specs, {})
        contributions = {result.id: len(_json(result.episode_map, {}))}
    else:
        if job.media_type == MediaType.movie:
            raise HTTPException(status_code=409, detail="电影资源不能组合多个候选")
        coverage, assignments = combine_result_coverage(results)
        complete = bool(coverage.get("expected_total")) and not coverage.get(
            "missing_total"
        )
        selected_filename = f"组合资源（{len(results)} 个分享，{coverage.get('found_total', 0)} 集）"
        selected_size = sum(
            int(video.get("size") or 0) for _result, video in assignments.values()
        )
        selected_specs = {"resolution": "混合规格", "confidence": "按集择优"}
        contributions = {
            result.id: sum(
                1
                for assigned_result, _video in assignments.values()
                if assigned_result.id == result.id
            )
            for result in results
        }
    can_allow_partial = (
        bool(payload.allow_partial)
        and job.scope == "item"
        and job.media_type in {MediaType.tv, MediaType.anime}
        and (
            int(coverage.get("found_total") or 0) > 0
            or sum(contributions.values()) > 0
        )
    )
    if not complete and not can_allow_partial:
        raise HTTPException(
            status_code=409,
            detail="候选组合后仍有缺集，未通过完整性校验",
        )
    current = None
    if job.media_item_id:
        query = select(MediaFile).where(
            MediaFile.media_item_id == job.media_item_id,
            MediaFile.status == ItemStatus.active,
        )
        if job.scope == "episode":
            query = query.where(MediaFile.episode_id == job.target_episode_id)
        row = (await db.execute(query.order_by(MediaFile.created_at).limit(1))).scalar_one_or_none()
        if row:
            current = {"filename": row.filename, "file_size": row.file_size, "resolution": row.resolution, "hdr": row.hdr_type, "codec": row.codec}
    token = secrets.token_urlsafe(24)
    job.confirmation_token = token
    job.selected_result_id = result_ids[0] if len(result_ids) == 1 else None
    job.selected_result_ids = json.dumps(result_ids)
    replacing = job.mode == "upgrade" and bool(job.media_item_id)
    return {
        "confirmation_token": token,
        "current": current,
        "selected": {
            "filename": selected_filename,
            "file_size": selected_size,
            "specs": selected_specs,
        },
        "source_count": len(results),
        "sources": [
            {
                "id": result.id,
                "candidate_title": result.candidate_title,
                "source_channel": result.source_channel,
                "contributed_episodes": contributions.get(result.id, 0),
            }
            for result in results
        ],
        "old_resources_replaced": replacing,
        "personal_copy_removed": replacing,
        "emby_refresh": "仅刷新受影响条目",
        "coverage_status": "complete" if complete else "partial",
        "allow_partial": bool(not complete and can_allow_partial),
        "coverage_detail": coverage,
        "scope": job.scope,
        "target_episode_id": job.target_episode_id,
    }


@router.post("/jobs/{job_id}/apply", status_code=202)
async def apply_result(job_id: str, payload: ApplyRequest, db: DbSession, settings: AppSettings, admin: CurrentAdmin):
    from internal.discovery.directed_search import apply_directed_search
    result_ids = _selection_ids(payload)
    await db.commit()
    try:
        return await apply_directed_search(
            job_id,
            result_ids,
            payload.confirmation_token,
            settings,
            allow_partial=payload.allow_partial,
        )
    except (ValueError, ApplicationDeferred) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/applications/{application_id}/retry", status_code=202)
async def retry_apply(application_id: str, db: DbSession, admin: CurrentAdmin):
    await db.commit()
    try:
        return await retry_application(application_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/applications/{application_id}/cancel")
async def cancel_apply(application_id: str, db: DbSession, settings: AppSettings, admin: CurrentAdmin):
    await db.commit()
    try:
        return await abandon_application(application_id, settings)
    except (ValueError, ApplicationDeferred) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LeaseUnavailable as exc:
        raise HTTPException(status_code=503, detail="资源协调服务暂时不可用，请稍后重试") from exc


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, db: DbSession, admin: CurrentAdmin):
    job = await db.scalar(select(DirectedSearchJob).where(
        DirectedSearchJob.id == job_id
    ).with_for_update())
    if not job:
        raise HTTPException(status_code=404, detail="定向搜索任务不存在")
    if await db.scalar(select(DirectedSearchApplication.id).where(
        DirectedSearchApplication.job_id == job_id,
        DirectedSearchApplication.active_key.is_not(None),
    )):
        raise HTTPException(status_code=409, detail="资源应用已确认，不能取消；失败阶段可安全重试")
    if job.status in {DirectedSearchJobStatus.failed, DirectedSearchJobStatus.expired}:
        raise HTTPException(status_code=409, detail="任务已经结束")
    job.status = DirectedSearchJobStatus.cancelled
    job.phase = "已取消"
    job.confirmation_token = None
    job.selected_result_ids = None
    return {"ok": True}
