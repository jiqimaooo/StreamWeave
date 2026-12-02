from __future__ import annotations

import json
from typing import Literal

from fastapi import APIRouter, File, HTTPException, Response, UploadFile
from pydantic import BaseModel, Field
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
from internal.security.audit import record_audit_log


router = APIRouter(prefix="/search-sources", tags=["search-sources"])


class ProviderUpdate(BaseModel):
    provider: Literal["pansou", "custom"]


class ChannelUpdate(BaseModel):
    enabled: bool


class BatchChannelUpdate(BaseModel):
    provider: Literal["pansou", "custom"]
    enabled: bool
    ids: list[str] = Field(default_factory=list, max_length=1000)
    health_status: Literal["healthy", "degraded", "unhealthy", "unknown"] | None = None


class CustomChannelCreate(BaseModel):
    channel_id: str = Field(min_length=1, max_length=256)
    name: str | None = Field(default=None, max_length=256)
    enabled: bool = True


async def _payload(db: DbSession, provider: str | None = None) -> dict:
    config = await get_search_source_config(db)
    selected = provider or config.provider
    if selected not in PROVIDERS:
        raise HTTPException(status_code=422, detail="不支持的搜索源")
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
    channel_ids = [row.channel_id for row in rows]
    indexed: dict[str, dict] = {}
    if channel_ids:
        indexed_rows = (
            await db.execute(
                select(
                    SearchIndexEntry.source_channel,
                    func.count(SearchIndexEntry.id),
                    func.max(SearchIndexEntry.last_seen_at),
                )
                .where(SearchIndexEntry.source_channel.in_(channel_ids))
                .group_by(SearchIndexEntry.source_channel)
            )
        ).all()
        indexed = {
            str(channel_id): {"count": int(count), "last_seen_at": last_seen_at}
            for channel_id, count, last_seen_at in indexed_rows
        }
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


@router.patch("/channels/batch")
async def batch_update_channels(
    payload: BatchChannelUpdate,
    db: DbSession,
    admin: CurrentAdmin,
):
    if not payload.ids and payload.health_status is None:
        raise HTTPException(status_code=422, detail="请指定要批量更新的频道或健康状态")
    stmt = select(SearchSourceChannel).where(SearchSourceChannel.provider == payload.provider)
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
    provider: Literal["pansou", "custom"] | None = None,
):
    config = await get_search_source_config(db)
    selected = provider or config.provider
    rows = (
        await db.execute(
            select(SearchSourceChannel)
            .where(SearchSourceChannel.provider == selected)
            .order_by(SearchSourceChannel.enabled.desc(), SearchSourceChannel.name.asc())
        )
    ).scalars().all()
    payload = {
        "channels": [
            {"name": row.name, "channel_id": row.channel_id, "enabled": row.enabled}
            for row in rows
        ]
    }
    return Response(
        content=json.dumps(payload, ensure_ascii=False, indent=2),
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="streamweave-{selected}-channels.json"'
        },
    )
