from __future__ import annotations

import json
from contextlib import suppress
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException
from sqlalchemy import or_, select
from sqlalchemy.orm import selectinload

from apps.api.deps import AppSettings, CurrentAdmin, DbSession
from internal.db.models import (
    CopyStatus,
    ItemStatus,
    MediaEpisode,
    MediaFile,
    MediaItem,
    MediaType,
    SourceStatus,
)
from internal.emby.client import EmbyClient
from internal.generator.catalog_generator import CatalogGenerator
from internal.metadata.poster import build_poster_url
from internal.catalog.quark_expand import expand_quark_shares
from internal.catalog.coordination import catalog_transaction
from internal.discovery.tmdb import (
    TMDBClient,
    hydrate_tmdb_metadata,
    match_trending_catalog,
)
from adapters.quark.direct import DirectQuarkAdapter
from adapters.quark.factory import get_quark_adapter
from internal.playback.health import (
    deep_probe_personal_file,
    refresh_passive_health,
)
from internal.transfer.service import TransferService

router = APIRouter(prefix="/catalog", tags=["catalog"])


def _json_object(value: str | None) -> dict:
    try:
        parsed = json.loads(value) if value else {}
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


@router.post("/regenerate")
async def regenerate(db: DbSession, settings: AppSettings, admin: CurrentAdmin):
    async with catalog_transaction(db):
        gen = CatalogGenerator(db, settings)
        result = await gen.generate_all()
        emby = await EmbyClient(settings).refresh_all_configured()
        return {
            "movies": result.movies,
            "shows": result.shows,
            "strm_files": result.strm_files,
            "nfo_files": result.nfo_files,
            "images": result.images,
            "errors": result.errors,
            "emby_refresh": emby,
        }


@router.post("/expand-quark-shares")
async def expand_sources(
    db: DbSession, settings: AppSettings, admin: CurrentAdmin, limit: int = 100
):
    async with catalog_transaction(db):
        adapter = get_quark_adapter(settings)
        if not isinstance(adapter, DirectQuarkAdapter):
            raise HTTPException(status_code=400, detail="QUARK_ADAPTER_MODE must be direct")
        expanded = await expand_quark_shares(db, adapter, limit=max(1, min(limit, 1000)))
        generated = await CatalogGenerator(db, settings).generate_all()
        emby = await EmbyClient(settings).refresh_all_configured()
        return {
            "items_scanned": expanded.items_scanned,
            "items_expanded": expanded.items_expanded,
            "files_created": expanded.files_created,
            "errors": expanded.errors + generated.errors,
            "strm_files": generated.strm_files,
            "emby_refresh": emby,
        }


@router.get("/discover/tmdb/trending")
async def tmdb_trending(
    settings: AppSettings,
    admin: CurrentAdmin,
    media_type: str = "movie",
    pages: int = 1,
):
    if media_type not in {"movie", "tv"}:
        raise HTTPException(status_code=422, detail="media_type 仅支持 movie 或 tv")
    client = TMDBClient(settings)
    if not client.configured:
        raise HTTPException(status_code=400, detail="TMDB credentials are not configured")
    try:
        items = await client.trending(media_type, pages=max(1, min(pages, 10)))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="TMDB 热门榜单请求失败，请稍后重试") from exc
    return {"items": items}


@router.post("/discover/tmdb/match")
async def tmdb_match(
    db: DbSession, settings: AppSettings, admin: CurrentAdmin, pages: int = 2
):
    async with catalog_transaction(db):
        client = TMDBClient(settings)
        if not client.configured:
            raise HTTPException(status_code=400, detail="TMDB credentials are not configured")
        result = await match_trending_catalog(db, client, pages=max(1, min(pages, 10)))
        generated = await CatalogGenerator(db, settings).generate_all()
        emby = await EmbyClient(settings).refresh_all_configured()
        return {
            "trending": result.trending,
            "matched": result.matched,
            "strm_files": generated.strm_files,
            "emby_refresh": emby,
        }


@router.get("/items")
async def list_items(
    db: DbSession,
    settings: AppSettings,
    admin: CurrentAdmin,
    query: str | None = None,
    limit: int = 50,
):
    stmt = select(MediaItem).options(
        selectinload(MediaItem.files).selectinload(MediaFile.sources)
    )
    search = str(query or "").strip()
    if search:
        pattern = f"%{search}%"
        stmt = stmt.where(
            or_(MediaItem.title.ilike(pattern), MediaItem.original_title.ilike(pattern))
        )
    stmt = stmt.where(MediaItem.status != ItemStatus.invalid).order_by(
        MediaItem.created_at.desc()
    ).limit(max(1, min(limit, 100)))
    result = await db.execute(stmt)
    items = result.scalars().all()
    payload = []
    for i in items:
        files = [row for row in i.files if row.status.value == "active"]
        primary_file = min(files, key=lambda row: min((source.priority for source in row.sources if source.status.value == "available"), default=10_000), default=None)
        sources = [source for row in files for source in row.sources if source.status.value == "available"]
        primary_source = min(sources, key=lambda row: row.priority, default=None)
        payload.append({
            "id": i.id,
            "media_type": i.media_type.value,
            "title": i.title,
            "year": i.year,
            "status": i.status.value,
            "tmdb_id": i.tmdb_id,
            "poster_path": i.poster_path,
            "poster_url": build_poster_url(i, settings),
            "current_file": ({"filename": primary_file.filename, "file_size": primary_file.file_size, "resolution": primary_file.resolution, "hdr": primary_file.hdr_type, "codec": primary_file.codec, "source_count": len(sources), "primary_source_channel": (primary_source.source_channel or primary_source.provider) if primary_source else None} if primary_file else None),
        })
    return payload


@router.get("/items/{media_item_id}/episodes")
async def list_item_episodes(
    media_item_id: str,
    db: DbSession,
    admin: CurrentAdmin,
):
    item = (
        await db.execute(
            select(MediaItem)
            .where(MediaItem.id == media_item_id)
            .options(
                selectinload(MediaItem.episodes)
                .selectinload(MediaEpisode.files)
                .selectinload(MediaFile.sources),
                selectinload(MediaItem.episodes)
                .selectinload(MediaEpisode.files)
                .selectinload(MediaFile.copies),
            )
        )
    ).scalar_one_or_none()
    if item is None:
        raise HTTPException(status_code=404, detail="媒体条目不存在")
    if item.media_type not in {MediaType.tv, MediaType.anime}:
        raise HTTPException(status_code=409, detail="只有电视剧和动漫支持单集替换")

    rows = []
    for episode in sorted(
        item.episodes,
        key=lambda value: (value.season_number, value.episode_number),
    ):
        active_files = [row for row in episode.files if row.status == ItemStatus.active]
        primary = min(
            active_files,
            key=lambda row: min(
                (
                    source.priority
                    for source in row.sources
                    if source.status == SourceStatus.available
                ),
                default=10_000,
            ),
            default=None,
        )
        rows.append(
            {
                "id": episode.id,
                "season_number": episode.season_number,
                "episode_number": episode.episode_number,
                "title": episode.title,
                "current_file": (
                    {
                        "id": primary.id,
                        "filename": primary.filename,
                        "file_size": primary.file_size,
                        "resolution": primary.resolution,
                        "hdr": primary.hdr_type,
                        "codec": primary.codec,
                        "health_status": primary.health_status,
                        "health_detail": _json_object(primary.health_detail),
                        "health_checked_at": primary.health_checked_at,
                        "has_ready_copy": any(
                            copy.status == CopyStatus.ready for copy in primary.copies
                        ),
                    }
                    if primary
                    else None
                ),
            }
        )
    return {
        "media_item_id": item.id,
        "title": item.title,
        "media_type": item.media_type.value,
        "episodes": rows,
    }


@router.post("/files/{media_file_id}/health-check")
async def check_file_health(
    media_file_id: str,
    db: DbSession,
    settings: AppSettings,
    admin: CurrentAdmin,
    deep: bool = False,
    mode: Literal["fast", "deep", "range"] | None = None,
    start_seconds: float | None = None,
    end_seconds: float | None = None,
):
    interval = None
    if mode == "range":
        from internal.playback.interval_probe import validate_interval
        try:
            interval = validate_interval(start_seconds, end_seconds)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    elif start_seconds is not None or end_seconds is not None:
        raise HTTPException(status_code=422, detail="起止时间仅适用于区间检查")
    if mode is not None:
        deep = mode in {"deep", "range"}
    media_file = await db.get(MediaFile, media_file_id)
    if media_file is None:
        raise HTTPException(status_code=404, detail="媒体文件不存在")

    previous_health = (
        media_file.health_status,
        media_file.health_detail,
        media_file.health_checked_at,
    )
    try:
        passive = await refresh_passive_health(db, settings, media_file_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not deep:
        return passive

    emby = EmbyClient(settings)
    try:
        if await emby.has_active_playback():
            raise HTTPException(
                status_code=409,
                detail="当前正在播放媒体，为避免抢占带宽，深入探测已延后",
            )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="暂时无法确认 Emby 播放状态") from exc

    from internal.playback.activity import media_read_activity
    from internal.common.leases import LeaseUnavailable, RedisLease
    from internal.common.redis import get_redis_client
    await db.commit()
    lease = RedisLease(await get_redis_client(), "media:health-probe", ttl=60,
                       allow_local=settings.app_env in {"test", "development"})
    try:
        if not await lease.acquire():
            raise HTTPException(status_code=409, detail="已有视频检查正在运行，请稍后重试")
        async with lease.keepalive(), media_read_activity(media_file_id, settings):
            return await _deep_health(
                db, settings, media_file, passive, interval=interval, previous_health=previous_health
            )
    except LeaseUnavailable as exc:
        raise HTTPException(status_code=409, detail="媒体资源正在维护，请稍后重试深入探测") from exc
    finally:
        with suppress(LeaseUnavailable):
            await lease.release()


async def _deep_health(db, settings, media_file, passive, *, interval=None, previous_health=None):
    media_file_id = media_file.id
    adapter = get_quark_adapter(settings)
    service = TransferService(db, adapter=adapter, settings=settings)
    copy = await service.get_ready_copy(media_file_id, verify=True)
    if copy is None:
        raise HTTPException(
            status_code=409,
            detail="该文件尚未转存完成，请播放或预热后再进行深入探测",
        )
    prefix_bytes = max(0, int(getattr(copy, "_streamweave_prefix_bytes", 0) or 0))
    await db.commit()
    personal = await adapter.get_personal_file(None, copy.quark_file_id)
    if not personal.exists:
        raise HTTPException(status_code=409, detail="个人空间中的缓存文件已失效")
    try:
        if interval:
            from internal.playback.interval_probe import probe_personal_interval
            deep_result = await probe_personal_interval(
                adapter, personal, media_file, *interval, prefix_bytes=prefix_bytes
            )
        else:
            deep_result = await deep_probe_personal_file(
                adapter, personal, media_file, prefix_bytes=prefix_bytes
            )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    combined_reasons = list(
        dict.fromkeys([*(passive.get("reasons") or []), *(deep_result.get("reasons") or [])])
    )
    material_reasons = [r for r in combined_reasons if r != "incomplete_probe"]
    if material_reasons:
        final_status = "warning"
    elif deep_result.get("status") == "unknown":
        final_status = "unknown"
    else:
        final_status = deep_result.get("status", "unknown")
    combined = {
        **deep_result,
        "status": final_status,
        "reasons": combined_reasons,
        "passive": passive,
    }
    if material_reasons and not deep_result.get("reasons"):
        combined["summary"] = passive.get("summary") or deep_result.get("summary")
    prev_status, prev_detail, prev_checked_at = (
        previous_health
        if previous_health is not None
        else (media_file.health_status, media_file.health_detail, media_file.health_checked_at)
    )
    # Do not erase a previously observed warning when an interval check timed out or hit the byte cap.
    if interval and final_status == "unknown" and prev_status == "warning":
        media_file.health_status = prev_status
        media_file.health_detail = prev_detail
        media_file.health_checked_at = prev_checked_at
    else:
        media_file.health_status = str(combined["status"])
        media_file.health_detail = json.dumps(
            combined, ensure_ascii=False, separators=(",", ":")
        )
        media_file.health_checked_at = datetime.now(timezone.utc)
    await db.commit()
    return combined


@router.post("/items/{media_item_id}/refresh-metadata")
async def refresh_item_metadata(
    media_item_id: str,
    db: DbSession,
    settings: AppSettings,
    admin: CurrentAdmin,
):
    async with catalog_transaction(db):
        item = await db.get(MediaItem, media_item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="媒体条目不存在")
        if not item.tmdb_id:
            raise HTTPException(status_code=400, detail="媒体条目没有 TMDB ID")
        client = TMDBClient(settings)
        if not client.configured:
            raise HTTPException(status_code=400, detail="TMDB 凭据尚未配置")
        episode_errors = await hydrate_tmdb_metadata(db, client, item)
        generated = await CatalogGenerator(db, settings).generate_all(
            item_ids={item.id}, fetch_episode_metadata=False
        )
        emby = (
            await EmbyClient(settings).notify_media_updated(generated.paths)
            if generated.paths
            else {"ok": True, "updated": 0}
        )
        return {
            "media_item_id": item.id,
            "metadata_refreshed": True,
            "episode_errors": episode_errors,
            "nfo_files": generated.nfo_files,
            "generation_errors": generated.errors,
            "emby_refresh": emby,
        }
