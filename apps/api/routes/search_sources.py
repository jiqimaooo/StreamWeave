from __future__ import annotations

import json
from typing import Literal

from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy import func, select

from apps.api.deps import CurrentAdmin, DbSession
from internal.db.models import SearchIndexEntry, SearchSourceChannel
from internal.discovery.search_sources import (
    PROVIDERS,
    get_search_source_config,
    parse_custom_channels,
    replace_provider_channels,
    sync_pansou_channels,
)
from internal.monitoring import add_event


router = APIRouter(prefix="/search-sources", tags=["search-sources"])


class ProviderUpdate(BaseModel):
    provider: Literal["pansou", "custom"]


class ChannelUpdate(BaseModel):
    enabled: bool


async def _payload(db: DbSession, provider: str | None = None) -> dict:
    config = await get_search_source_config(db)
    selected = provider or config.provider
    if selected not in PROVIDERS:
        raise HTTPException(status_code=422, detail="不支持的搜索源")
    indexed_rows = (
        await db.execute(
            select(
                SearchIndexEntry.source_channel,
                func.count(SearchIndexEntry.id),
                func.max(SearchIndexEntry.last_seen_at),
            )
            .where(SearchIndexEntry.source_channel.is_not(None))
            .group_by(SearchIndexEntry.source_channel)
        )
    ).all()
    indexed = {
        str(channel_id): {"count": int(count), "last_seen_at": last_seen_at}
        for channel_id, count, last_seen_at in indexed_rows
    }
    rows = (
        await db.execute(
            select(SearchSourceChannel)
            .where(SearchSourceChannel.provider == selected)
            .order_by(
                SearchSourceChannel.health_score.desc(),
                SearchSourceChannel.enabled.desc(),
                SearchSourceChannel.name.asc(),
            )
        )
    ).scalars().all()
    channels = []
    for row in rows:
        index = indexed.get(row.channel_id, {})
        channels.append(
            {
                "id": row.id,
                "channel_id": row.channel_id,
                "name": row.name,
                "enabled": row.enabled,
                "health_status": row.health_status,
                "health_score": row.health_score,
                "fetch_count": row.fetch_count,
                "success_count": row.success_count,
                "consecutive_failures": row.consecutive_failures,
                "quark_links_found": row.quark_links_found,
                "indexed_links": index.get("count", 0),
                "average_latency_ms": row.average_latency_ms,
                "last_checked_at": row.last_checked_at,
                "last_success_at": row.last_success_at,
                "last_post_at": row.last_post_at,
                "last_indexed_at": index.get("last_seen_at"),
                "last_error": row.last_error,
            }
        )
    return {
        "provider": config.provider,
        "view_provider": selected,
        "last_synced_at": config.last_synced_at,
        "last_sync_error": config.last_sync_error,
        "summary": {
            "total": len(rows),
            "enabled": sum(row.enabled for row in rows),
            "healthy": sum(row.health_status == "healthy" for row in rows),
            "degraded": sum(row.health_status == "degraded" for row in rows),
            "unhealthy": sum(row.health_status == "unhealthy" for row in rows),
            "unknown": sum(row.health_status == "unknown" for row in rows),
        },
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
    if payload.provider == "pansou":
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
