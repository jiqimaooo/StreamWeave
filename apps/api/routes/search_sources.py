from __future__ import annotations

import json
from typing import Literal

from fastapi import APIRouter, File, HTTPException, Response, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from apps.api.deps import CurrentAdmin, DbSession
from internal.db.models import SearchIndexEntry, SearchSourceChannel
from internal.discovery.search_sources import (
    CLEANUP_CATEGORIES,
    CURATED_QUARK_CHANNELS,
    DEFAULT_STALE_CHANNEL_DAYS,
    PROVIDERS,
    active_providers,
    classify_channel_cleanup,
    cleanup_and_mute_channels,
    disable_noise_channels,
    get_muted_channels,
    get_search_source_config,
    is_dead_channel_title,
    merge_curated_channels,
    mute_channels,
    noise_reason,
    parse_custom_channels,
    replace_provider_channels,
    sync_pansou_channels,
    unmute_channels,
)
from internal.monitoring import add_event
from internal.security.audit import record_audit_log


router = APIRouter(prefix="/search-sources", tags=["search-sources"])


class ProviderUpdate(BaseModel):
    provider: Literal["hybrid", "pansou", "custom"]


class ChannelUpdate(BaseModel):
    enabled: bool


class BatchChannelUpdate(BaseModel):
    provider: Literal["hybrid", "pansou", "custom"]
    enabled: bool
    ids: list[str] = Field(default_factory=list, max_length=1000)
    health_status: Literal["healthy", "degraded", "unhealthy", "unknown"] | None = None


class CuratedImportRequest(BaseModel):
    activate_hybrid: bool = True
    cleanup_noise: bool = True


class NoiseCleanupRequest(BaseModel):
    provider: Literal["hybrid", "pansou", "custom"] | None = None
    stale_days: int = Field(default=DEFAULT_STALE_CHANNEL_DAYS, ge=0, le=3650)


class CleanupMuteRequest(BaseModel):
    provider: Literal["hybrid", "pansou", "custom"] | None = None
    categories: list[Literal["unhealthy", "non_quark", "stale", "non_media"]] = Field(
        default_factory=lambda: list(CLEANUP_CATEGORIES)
    )
    stale_days: int = Field(default=DEFAULT_STALE_CHANNEL_DAYS, ge=0, le=3650)


class MuteChannelsRequest(BaseModel):
    provider: Literal["hybrid", "pansou", "custom"] | None = None
    channel_ids: list[str] = Field(min_length=1, max_length=1000)
    reason: str | None = Field(default=None, max_length=128)


class UnmuteChannelsRequest(BaseModel):
    provider: Literal["hybrid", "pansou", "custom"] | None = None
    channel_ids: list[str] = Field(min_length=1, max_length=1000)
    enable: bool = True


class CustomChannelCreate(BaseModel):
    channel_id: str = Field(min_length=1, max_length=256)
    name: str | None = Field(default=None, max_length=256)
    enabled: bool = True


def _channel_sort_tier(row: SearchSourceChannel) -> int:
    """Four-tier ordering: enabled-normal -> enabled-unhealthy -> disabled-normal -> disabled-unhealthy."""
    unhealthy = row.health_status == "unhealthy" or is_dead_channel_title(row.name)
    if row.enabled and not unhealthy:
        return 0
    if row.enabled and unhealthy:
        return 1
    if not row.enabled and not unhealthy:
        return 2
    return 3


async def _payload(db: DbSession, provider: str | None = None) -> dict:
    config = await get_search_source_config(db)
    selected = provider or config.provider
    if selected not in PROVIDERS:
        raise HTTPException(status_code=422, detail="不支持的搜索源")
    buckets = active_providers(selected)
    muted_map = await get_muted_channels(db)
    raw_rows = (
        await db.execute(
            select(SearchSourceChannel)
            .where(SearchSourceChannel.provider.in_(buckets))
            .order_by(
                SearchSourceChannel.health_score.desc(),
                SearchSourceChannel.enabled.desc(),
                SearchSourceChannel.name.asc(),
            )
        )
    ).scalars().all()
    # In hybrid view, deduplicate same channel_id across pansou & custom (custom metadata preferred).
    rows: list[SearchSourceChannel] = []
    if selected == "hybrid":
        by_cid: dict[str, SearchSourceChannel] = {}
        for row in sorted(
            raw_rows,
            key=lambda r: (
                0 if r.provider == "custom" else 1,
                -(int(r.health_score or 0)),
                0 if r.enabled else 1,
                str(r.name or "").lower(),
            ),
        ):
            key = row.channel_id.lower()
            if key not in by_cid:
                by_cid[key] = row
        rows = list(by_cid.values())
    else:
        rows = list(raw_rows)

    visible_rows = sorted(
        [row for row in rows if row.channel_id.lower() not in muted_map],
        key=lambda r: (
            _channel_sort_tier(r),
            -(int(r.health_score or 0)),
            str(r.name or "").lower(),
        ),
    )
    muted_row_by_key = {
        row.channel_id.lower(): row
        for row in rows
        if row.channel_id.lower() in muted_map
    }

    all_channel_ids = list(
        {
            *(row.channel_id for row in rows),
            *(meta["channel_id"] for meta in muted_map.values()),
        }
    )
    indexed: dict[str, dict] = {}
    if all_channel_ids:
        indexed_rows = (
            await db.execute(
                select(
                    SearchIndexEntry.source_channel,
                    func.count(SearchIndexEntry.id),
                    func.max(SearchIndexEntry.last_seen_at),
                )
                .where(SearchIndexEntry.source_channel.in_(all_channel_ids))
                .group_by(SearchIndexEntry.source_channel)
            )
        ).all()
        indexed = {
            str(channel_id).lower(): {"count": int(count), "last_seen_at": last_seen_at}
            for channel_id, count, last_seen_at in indexed_rows
        }

    custom_ids = {
        str(cid).lower()
        for cid in (
            await db.execute(
                select(SearchSourceChannel.channel_id).where(
                    SearchSourceChannel.provider == "custom"
                )
            )
        ).scalars().all()
    }
    curated_ids = {c.channel_id.lower() for c in CURATED_QUARK_CHANNELS}

    channels = []
    noise_enabled_count = 0
    cleanup_summary = {
        "total": 0,
        "unhealthy": 0,
        "non_quark": 0,
        "stale": 0,
        "non_media": 0,
    }
    for row in visible_rows:
        key = row.channel_id.lower()
        index = indexed.get(key, {})
        indexed_links = int(index.get("count", 0))
        cleanup_category, cleanup_reason = classify_channel_cleanup(
            row.channel_id,
            row.name,
            health_status=str(row.health_status or "unknown"),
            fetch_count=int(row.fetch_count or 0),
            quark_links_found=int(row.quark_links_found or 0),
            indexed_links=indexed_links,
            last_post_at=row.last_post_at,
            stale_days=DEFAULT_STALE_CHANNEL_DAYS,
        )
        if cleanup_category in cleanup_summary:
            cleanup_summary[cleanup_category] += 1
            cleanup_summary["total"] += 1
        reason = noise_reason(
            row.channel_id,
            row.name,
            fetch_count=int(row.fetch_count or 0),
            quark_links_found=int(row.quark_links_found or 0),
            indexed_links=indexed_links,
            last_post_at=row.last_post_at,
            stale_days=DEFAULT_STALE_CHANNEL_DAYS,
        )
        if row.enabled and reason is not None:
            noise_enabled_count += 1
        channels.append(
            {
                "id": row.id,
                "provider": row.provider,
                "channel_id": row.channel_id,
                "name": row.name,
                "enabled": row.enabled,
                "is_curated": key in curated_ids,
                "noise_reason": reason,
                "cleanup_category": cleanup_category,
                "cleanup_reason": cleanup_reason,
                "health_status": row.health_status,
                "health_score": row.health_score,
                "fetch_count": row.fetch_count,
                "success_count": row.success_count,
                "consecutive_failures": row.consecutive_failures,
                "quark_links_found": row.quark_links_found,
                "indexed_links": indexed_links,
                "average_latency_ms": row.average_latency_ms,
                "last_checked_at": row.last_checked_at,
                "last_success_at": row.last_success_at,
                "last_post_at": row.last_post_at,
                "last_indexed_at": index.get("last_seen_at"),
                "last_error": row.last_error,
            }
        )

    muted_channels = []
    for key, meta in muted_map.items():
        row = muted_row_by_key.get(key)
        if selected == "custom" and row is None:
            continue
        index = indexed.get(key, {})
        muted_channels.append(
            {
                "channel_id": row.channel_id if row is not None else meta["channel_id"],
                "name": row.name if row is not None else meta["name"],
                "provider": row.provider if row is not None else None,
                "reason": meta.get("reason") or "已屏蔽",
                "category": meta.get("category") or "manual",
                "muted_at": meta.get("muted_at") or None,
                "health_status": row.health_status if row is not None else "unknown",
                "health_score": row.health_score if row is not None else 0,
                "quark_links_found": row.quark_links_found if row is not None else 0,
                "indexed_links": int(index.get("count", 0)),
                "in_catalog": row is not None,
            }
        )
    muted_channels.sort(
        key=lambda item: (str(item.get("muted_at") or ""), str(item.get("name") or "").lower()),
        reverse=True,
    )

    return {
        "provider": config.provider,
        "view_provider": selected,
        "last_synced_at": config.last_synced_at,
        "last_sync_error": config.last_sync_error,
        "summary": {
            "total": len(visible_rows),
            "enabled": sum(row.enabled for row in visible_rows),
            "healthy": sum(row.health_status == "healthy" for row in visible_rows),
            "degraded": sum(row.health_status == "degraded" for row in visible_rows),
            "unhealthy": sum(row.health_status == "unhealthy" for row in visible_rows),
            "unknown": sum(row.health_status == "unknown" for row in visible_rows),
        },
        "noise_enabled_count": noise_enabled_count,
        "cleanup_summary": cleanup_summary,
        "muted_count": len(muted_channels),
        "muted_channels": muted_channels,
        "curated_total": len(CURATED_QUARK_CHANNELS),
        "curated_installed": sum(1 for cid in curated_ids if cid in custom_ids),
        "curated_channels": [
            {
                "channel_id": item.channel_id,
                "name": item.name,
                "category": item.category,
                "note": item.note,
                "installed": item.channel_id.lower() in custom_ids,
            }
            for item in CURATED_QUARK_CHANNELS
        ],
        "channels": channels,
    }


@router.get("")
async def list_search_sources(
    db: DbSession,
    admin: CurrentAdmin,
    provider: str | None = None,
):
    return await _payload(db, provider)


@router.put("/provider")
async def update_provider(payload: ProviderUpdate, db: DbSession, admin: CurrentAdmin):
    config = await get_search_source_config(db)
    if payload.provider in {"pansou", "hybrid"}:
        count = int(
            (
                await db.execute(
                    select(func.count()).select_from(SearchSourceChannel).where(
                        SearchSourceChannel.provider == "pansou"
                    )
                )
            ).scalar()
            or 0
        )
        if count == 0:
            try:
                await sync_pansou_channels(db)
            except Exception as exc:
                await db.commit()
                raise HTTPException(
                    status_code=502,
                    detail=f"盘搜频道同步失败：{str(exc) or type(exc).__name__}",
                ) from exc
    config.provider = payload.provider
    await add_event(
        db,
        level="info",
        module="search_sources",
        event_type="search_sources.provider_updated",
        message=f"搜索来源已切换为 {payload.provider}",
    )
    await db.flush()
    return await _payload(db)


@router.post("/curated/import")
async def import_curated_channels(
    payload: CuratedImportRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    result = await merge_curated_channels(
        db,
        activate_hybrid=payload.activate_hybrid,
        cleanup_noise=payload.cleanup_noise,
    )
    await record_audit_log(
        db,
        actor=admin.username,
        action="search_sources.curated_imported",
        detail=result,
    )
    await add_event(
        db,
        level="info",
        module="search_sources",
        event_type="search_sources.curated_imported",
        message=(
            f"精选夸克频道导入完成：新增 {result['created']} 个、更新 {result['updated']} 个"
            + (f"，并停用 {result['noise_disabled']} 个噪声频道" if result["noise_disabled"] else "")
        ),
        detail=result,
    )
    await db.flush()
    return {"result": result, "sources": await _payload(db, result["provider"])}


@router.post("/cleanup-noise")
async def cleanup_noise_channels(
    payload: NoiseCleanupRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    config = await get_search_source_config(db)
    target_provider = payload.provider or config.provider
    result = await disable_noise_channels(
        db,
        provider=target_provider,
        stale_days=payload.stale_days,
    )
    await record_audit_log(
        db,
        actor=admin.username,
        action="search_sources.noise_cleaned",
        detail={"provider": target_provider, **result},
    )
    await add_event(
        db,
        level="info",
        module="search_sources",
        event_type="search_sources.noise_cleaned",
        message=f"已一键停用 {result['disabled']} 个噪声/零夸克频道",
        detail={"provider": target_provider, **result},
    )
    await db.flush()
    return {"result": result, "sources": await _payload(db, target_provider)}


@router.post("/cleanup-mute")
async def cleanup_mute_channels(
    payload: CleanupMuteRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    config = await get_search_source_config(db)
    target_provider = payload.provider or config.provider
    result = await cleanup_and_mute_channels(
        db,
        provider=target_provider,
        categories=payload.categories,
        stale_days=payload.stale_days,
    )
    await record_audit_log(
        db,
        actor=admin.username,
        action="search_sources.cleanup_muted",
        detail={
            "provider": target_provider,
            "requested_categories": list(payload.categories),
            **result,
        },
    )
    await add_event(
        db,
        level="info",
        module="search_sources",
        event_type="search_sources.cleanup_muted",
        message=f"已一键清理并屏蔽 {result['muted']} 个失效/非夸克/噪声频道（盘搜同步不再复活）",
        detail={"provider": target_provider, **result},
    )
    await db.flush()
    return {"result": result, "sources": await _payload(db, target_provider)}


@router.post("/channels/mute")
async def mute_search_channels(
    payload: MuteChannelsRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    config = await get_search_source_config(db)
    target_provider = payload.provider or config.provider
    normalized_keys = {cid.strip().lower() for cid in payload.channel_ids if cid.strip()}
    if not normalized_keys:
        raise HTTPException(status_code=422, detail="请指定要屏蔽的频道")
    rows = (
        await db.execute(
            select(SearchSourceChannel).where(
                func.lower(SearchSourceChannel.channel_id).in_(normalized_keys)
            )
        )
    ).scalars().all()
    by_key: dict[str, SearchSourceChannel] = {}
    for row in rows:
        key = row.channel_id.lower()
        if key not in by_key or row.provider == "custom":
            by_key[key] = row
    entries = []
    for cid in payload.channel_ids:
        raw_cid = cid.strip()
        if not raw_cid:
            continue
        row = by_key.get(raw_cid.lower())
        entries.append(
            {
                "channel_id": row.channel_id if row is not None else raw_cid,
                "name": row.name if row is not None else raw_cid,
                "reason": payload.reason or "手动屏蔽",
                "category": "manual",
            }
        )
    result = await mute_channels(db, entries)
    await record_audit_log(
        db,
        actor=admin.username,
        action="search_sources.channels_muted",
        detail={"provider": target_provider, "channel_ids": [e["channel_id"] for e in entries], **result},
    )
    await add_event(
        db,
        level="info",
        module="search_sources",
        event_type="search_sources.channels_muted",
        message=f"已屏蔽并移出主列表 {result['muted']} 个搜索频道",
        detail={"provider": target_provider, "count": result["muted"]},
    )
    await db.flush()
    return {"result": result, "sources": await _payload(db, target_provider)}


@router.post("/channels/unmute")
async def unmute_search_channels(
    payload: UnmuteChannelsRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    config = await get_search_source_config(db)
    target_provider = payload.provider or config.provider
    result = await unmute_channels(
        db,
        payload.channel_ids,
        enable_rows=payload.enable,
    )
    await record_audit_log(
        db,
        actor=admin.username,
        action="search_sources.channels_unmuted",
        detail={"provider": target_provider, "channel_ids": payload.channel_ids, **result},
    )
    await add_event(
        db,
        level="info",
        module="search_sources",
        event_type="search_sources.channels_unmuted",
        message=f"已恢复 {result['restored']} 个被屏蔽的搜索频道",
        detail={"provider": target_provider, **result},
    )
    await db.flush()
    return {"result": result, "sources": await _payload(db, target_provider)}


@router.post("/pansou/sync")
async def sync_pansou(db: DbSession, admin: CurrentAdmin):
    try:
        result = await sync_pansou_channels(db)
    except Exception as exc:
        await db.commit()
        raise HTTPException(
            status_code=502,
            detail=f"盘搜频道同步失败：{str(exc) or type(exc).__name__}",
        ) from exc
    await add_event(
        db,
        level="info",
        module="search_sources",
        event_type="search_sources.pansou_synced",
        message=f"盘搜频道同步完成，共 {result['total']} 个频道",
        detail=result,
    )
    return {"result": result, "sources": await _payload(db, "pansou")}


@router.post("/custom/import")
async def import_custom_channels(
    db: DbSession,
    admin: CurrentAdmin,
    file: UploadFile = File(...),
):
    raw = await file.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise HTTPException(status_code=413, detail="JSON 文件不能超过 1 MB")
    try:
        payload = json.loads(raw.decode("utf-8-sig"))
        channels = parse_custom_channels(payload)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"JSON 导入失败：{exc}") from exc
    created, updated, removed = await replace_provider_channels(db, "custom", channels)
    config = await get_search_source_config(db)
    config.provider = "custom"
    await add_event(
        db,
        level="info",
        module="search_sources",
        event_type="search_sources.custom_imported",
        message=f"自定义频道导入完成，共 {len(channels)} 个频道",
        detail={"created": created, "updated": updated, "removed": removed},
    )
    await db.flush()
    return {
        "result": {
            "total": len(channels),
            "created": created,
            "updated": updated,
            "removed": removed,
        },
        "sources": await _payload(db, "custom"),
    }


@router.patch("/channels/batch")
async def batch_update_channels(
    payload: BatchChannelUpdate,
    db: DbSession,
    admin: CurrentAdmin,
):
    if not payload.ids and payload.health_status is None:
        raise HTTPException(status_code=422, detail="请指定要批量更新的频道或健康状态")
    buckets = active_providers(payload.provider)
    stmt = select(SearchSourceChannel).where(SearchSourceChannel.provider.in_(buckets))
    if payload.ids:
        stmt = stmt.where(SearchSourceChannel.id.in_(payload.ids))
    if payload.health_status is not None:
        stmt = stmt.where(SearchSourceChannel.health_status == payload.health_status)
    rows = (await db.execute(stmt)).scalars().all()
    updated = 0
    for row in rows:
        if row.enabled != payload.enabled:
            row.enabled = payload.enabled
            updated += 1
    await record_audit_log(
        db,
        actor=admin.username,
        action="search_sources.batch_updated",
        detail={
            "provider": payload.provider,
            "enabled": payload.enabled,
            "health_status": payload.health_status,
            "updated": updated,
        },
    )
    await add_event(
        db,
        level="info",
        module="search_sources",
        event_type="search_sources.channels_batch_updated",
        message=f"批量{'启用' if payload.enabled else '停用'}了 {updated} 个搜索频道",
    )
    await db.flush()
    return {"updated": updated, "sources": await _payload(db, payload.provider)}


@router.patch("/channels/{channel_row_id}")
async def update_channel(
    channel_row_id: str,
    payload: ChannelUpdate,
    db: DbSession,
    admin: CurrentAdmin,
):
    row = await db.get(SearchSourceChannel, channel_row_id)
    if row is None:
        raise HTTPException(status_code=404, detail="频道不存在")
    row.enabled = payload.enabled
    config = await get_search_source_config(db)
    if config.provider == "hybrid":
        peers = (
            await db.execute(
                select(SearchSourceChannel).where(
                    func.lower(SearchSourceChannel.channel_id) == row.channel_id.lower()
                )
            )
        ).scalars().all()
        for peer in peers:
            peer.enabled = payload.enabled
    await add_event(
        db,
        level="info",
        module="search_sources",
        event_type="search_sources.channel_updated",
        message=f"频道 {row.channel_id} 已{'启用' if row.enabled else '停用'}",
        detail={"provider": row.provider, "channel_id": row.channel_id},
    )
    await db.flush()
    return await _payload(db, row.provider)


@router.post("/custom/channels")
async def add_custom_channel(
    payload: CustomChannelCreate,
    db: DbSession,
    admin: CurrentAdmin,
):
    try:
        parsed = parse_custom_channels(
            [{"channel_id": payload.channel_id, "name": payload.name or payload.channel_id, "enabled": payload.enabled}]
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"频道格式不正确：{exc}") from exc
    if not parsed:
        raise HTTPException(status_code=422, detail="请提供有效的频道 ID 或链接")
    definition = parsed[0]
    existing = (
        await db.execute(
            select(SearchSourceChannel).where(
                SearchSourceChannel.provider == "custom",
                SearchSourceChannel.channel_id == definition.channel_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.name = definition.name
        existing.enabled = definition.enabled
    else:
        db.add(
            SearchSourceChannel(
                provider="custom",
                channel_id=definition.channel_id,
                name=definition.name,
                enabled=definition.enabled,
            )
        )
    # 若用户手动新增曾被屏蔽的频道，自动解除屏蔽以便立即可见
    await unmute_channels(db, [definition.channel_id], enable_rows=False)
    await record_audit_log(
        db,
        actor=admin.username,
        action="search_sources.custom_channel_added",
        detail={"channel_id": definition.channel_id, "name": definition.name},
    )
    await db.flush()
    return await _payload(db, "custom")


@router.delete("/custom/channels/{channel_row_id}")
async def delete_custom_channel(
    channel_row_id: str,
    db: DbSession,
    admin: CurrentAdmin,
):
    row = await db.get(SearchSourceChannel, channel_row_id)
    if row is None or row.provider != "custom":
        raise HTTPException(status_code=404, detail="自定义频道不存在")
    channel_id = row.channel_id
    await db.delete(row)
    await record_audit_log(
        db,
        actor=admin.username,
        action="search_sources.custom_channel_deleted",
        detail={"channel_id": channel_id},
    )
    await db.flush()
    return await _payload(db, "custom")


@router.get("/export")
async def export_channels(
    db: DbSession,
    admin: CurrentAdmin,
    provider: Literal["hybrid", "pansou", "custom"] | None = None,
):
    config = await get_search_source_config(db)
    selected = provider or config.provider
    buckets = active_providers(selected)
    rows = (
        await db.execute(
            select(SearchSourceChannel)
            .where(SearchSourceChannel.provider.in_(buckets))
            .order_by(SearchSourceChannel.enabled.desc(), SearchSourceChannel.name.asc())
        )
    ).scalars().all()
    seen_export: set[str] = set()
    exported = []
    for row in sorted(rows, key=lambda r: (0 if r.provider == "custom" else 1, 0 if r.enabled else 1, r.name)):
        key = row.channel_id.lower()
        if key in seen_export:
            continue
        seen_export.add(key)
        exported.append({"name": row.name, "channel_id": row.channel_id, "enabled": row.enabled})
    payload = {"channels": exported}
    return Response(
        content=json.dumps(payload, ensure_ascii=False, indent=2),
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="streamweave-{selected}-channels.json"'
        },
    )
