"""API routes for managing curated Douban chart Emby collections."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from apps.api.deps import CurrentAdmin, DbSession
from internal.config.runtime import get_effective_settings
from internal.db.base import get_session_factory
from internal.db.models import SystemSetting
from internal.discovery.douban_collections import (
    DOUBAN_COLLECTION_MAP,
    build_collections_overview,
    list_collection_entries,
    parse_enabled_collections,
    reconcile_all_douban_collections,
    serialize_enabled_collections,
)
from internal.discovery.douban_poster import VALID_POSTER_STYLES, normalize_poster_style
from internal.monitoring import add_event
from internal.security.audit import record_audit_log

logger = logging.getLogger("streamweave.douban_collections")

router = APIRouter(prefix="/douban-collections", tags=["douban-collections"])

_background_tasks: set[asyncio.Task] = set()


class ToggleCollectionItem(BaseModel):
    key: str
    enabled: bool


class UpdateCollectionsConfigRequest(BaseModel):
    enabled_keys: list[str] | None = None
    toggle: ToggleCollectionItem | None = None
    show_rank_prefix: bool | None = None
    auto_supplement: bool | None = None
    poster_style: str | None = None
    sync_now: bool = True


class SyncCollectionsRequest(BaseModel):
    keys: list[str] | None = None
    refresh_source: bool = True
    force_posters: bool = False


def _spawn_reconcile(
    *,
    refresh_source: bool,
    only_keys: list[str] | None,
    force_posters: bool = False,
) -> None:
    async def _runner() -> None:
        factory = get_session_factory()
        try:
            async with factory() as session:
                settings = await get_effective_settings(session)
                await reconcile_all_douban_collections(
                    session,
                    settings,
                    refresh_source=refresh_source,
                    only_keys=only_keys,
                    force_posters=force_posters,
                )
                await session.commit()
        except Exception:  # noqa: BLE001
            logger.exception(
                "Background Douban collections reconcile failed only_keys=%s",
                only_keys,
            )

    task = asyncio.create_task(_runner())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _upsert_setting(db: DbSession, key: str, value: str) -> None:
    row = await db.get(SystemSetting, key)
    if row is None:
        row = SystemSetting(key=key, is_secret=False, value=value)
        db.add(row)
    else:
        row.is_secret = False
        row.value = value


@router.get("")
async def get_douban_collections(db: DbSession, admin: CurrentAdmin):
    settings = await get_effective_settings(db)
    return await build_collections_overview(db, settings)


@router.patch("/config")
async def update_douban_collections_config(
    body: UpdateCollectionsConfigRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    settings = await get_effective_settings(db)
    previous_enabled = parse_enabled_collections(settings.douban_enabled_collections)
    next_enabled = list(previous_enabled)
    changed_fields: list[str] = []
    affected_keys: set[str] = set()

    if body.enabled_keys is not None:
        unknown = [key for key in body.enabled_keys if key not in DOUBAN_COLLECTION_MAP]
        if unknown:
            raise HTTPException(
                status_code=422,
                detail=f"包含未知的豆瓣榜单标识：{', '.join(unknown)}",
            )
        next_enabled = parse_enabled_collections(body.enabled_keys)
        if next_enabled != previous_enabled:
            affected_keys |= set(previous_enabled) ^ set(next_enabled)
            await _upsert_setting(
                db,
                "douban_enabled_collections",
                serialize_enabled_collections(next_enabled),
            )
            changed_fields.append("douban_enabled_collections")

    if body.toggle is not None:
        key = body.toggle.key.strip()
        if key not in DOUBAN_COLLECTION_MAP:
            raise HTTPException(status_code=422, detail=f"未知的豆瓣榜单标识：{key}")
        next_set = set(next_enabled)
        if body.toggle.enabled:
            next_set.add(key)
        else:
            next_set.discard(key)
        updated_enabled = parse_enabled_collections(list(next_set))
        if updated_enabled != next_enabled or (key in next_set) != (key in set(previous_enabled)):
            next_enabled = updated_enabled
            affected_keys.add(key)
            await _upsert_setting(
                db,
                "douban_enabled_collections",
                serialize_enabled_collections(next_enabled),
            )
            if "douban_enabled_collections" not in changed_fields:
                changed_fields.append("douban_enabled_collections")

    prefix_changed = False
    if body.show_rank_prefix is not None and bool(body.show_rank_prefix) != bool(
        settings.douban_collections_show_rank_prefix
    ):
        await _upsert_setting(
            db,
            "douban_collections_show_rank_prefix",
            "true" if body.show_rank_prefix else "false",
        )
        changed_fields.append("douban_collections_show_rank_prefix")
        prefix_changed = True
        affected_keys |= set(next_enabled)

    if body.auto_supplement is not None and bool(body.auto_supplement) != bool(
        settings.douban_collections_auto_supplement
    ):
        await _upsert_setting(
            db,
            "douban_collections_auto_supplement",
            "true" if body.auto_supplement else "false",
        )
        changed_fields.append("douban_collections_auto_supplement")

    poster_style_changed = False
    if body.poster_style is not None:
        cleaned_style = body.poster_style.strip().lower()
        if cleaned_style not in VALID_POSTER_STYLES:
            raise HTTPException(
                status_code=422,
                detail=f"不支持的封面风格：{body.poster_style}",
            )
        current_style = normalize_poster_style(settings.douban_collections_poster_style)
        if cleaned_style != current_style:
            await _upsert_setting(
                db,
                "douban_collections_poster_style",
                cleaned_style,
            )
            changed_fields.append("douban_collections_poster_style")
            poster_style_changed = True
            affected_keys |= set(next_enabled)

    if changed_fields:
        await record_audit_log(
            db,
            actor=admin.username,
            action="douban_collections.config_updated",
            detail={
                "fields": changed_fields,
                "enabled_count": len(next_enabled),
                "affected_keys": sorted(affected_keys),
            },
        )
        await add_event(
            db,
            level="info",
            module="douban_collections",
            event_type="douban_collections.updated",
            message=f"已更新豆瓣合集榜单配置（当前启用 {len(next_enabled)} 个榜单）",
            detail={"affected_keys": sorted(affected_keys)},
        )
    await db.flush()
    await db.commit()

    refreshed_settings = await get_effective_settings(db)
    should_sync = bool(body.sync_now and affected_keys and refreshed_settings.app_env != "test")
    if should_sync:
        _spawn_reconcile(
            refresh_source=False,
            only_keys=sorted(affected_keys),
            force_posters=poster_style_changed,
        )

    overview = await build_collections_overview(db, refreshed_settings)
    overview["sync_triggered"] = should_sync
    overview["affected_keys"] = sorted(affected_keys)
    return overview


@router.post("/sync")
async def trigger_douban_collections_sync(
    body: SyncCollectionsRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    settings = await get_effective_settings(db)
    enabled = parse_enabled_collections(settings.douban_enabled_collections)
    if body.keys is not None:
        unknown = [key for key in body.keys if key not in DOUBAN_COLLECTION_MAP]
        if unknown:
            raise HTTPException(
                status_code=422,
                detail=f"包含未知的豆瓣榜单标识：{', '.join(unknown)}",
            )
        target_keys = [key for key in body.keys if key in DOUBAN_COLLECTION_MAP]
    else:
        target_keys = enabled

    if not target_keys:
        return {
            "ok": True,
            "queued": False,
            "keys": [],
            "message": "当前未开启任何豆瓣榜单合集",
        }

    await add_event(
        db,
        level="info",
        module="douban_collections",
        event_type="douban_collections.sync_triggered",
        message=(
            f"已手动触发 {len(target_keys)} 个豆瓣合集封面重绘"
            if body.force_posters and not body.refresh_source
            else f"已手动触发 {len(target_keys)} 个豆瓣合集榜单同步"
        ),
        detail={
            "keys": target_keys,
            "refresh_source": body.refresh_source,
            "force_posters": body.force_posters,
        },
    )
    await db.flush()
    await db.commit()

    if settings.app_env != "test":
        _spawn_reconcile(
            refresh_source=bool(body.refresh_source),
            only_keys=target_keys,
            force_posters=bool(body.force_posters),
        )

    return {
        "ok": True,
        "queued": True,
        "keys": target_keys,
        "message": (
            f"已提交 {len(target_keys)} 个合集的封面重绘任务，几秒后将在 Emby 中生效"
            if body.force_posters and not body.refresh_source
            else f"已提交 {len(target_keys)} 个榜单的后台同步任务，几秒后将在 Emby 合集中生效"
        ),
    }


@router.get("/{chart_key}/items")
async def get_douban_collection_items(
    chart_key: str,
    db: DbSession,
    admin: CurrentAdmin,
):
    spec = DOUBAN_COLLECTION_MAP.get(chart_key)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"豆瓣榜单不存在：{chart_key}")
    items = await list_collection_entries(db, chart_key)
    return {
        "chart": {
            "key": spec.key,
            "name": spec.name,
            "group": spec.group,
            "group_label": spec.group_label,
            "media_type": spec.media_type,
            "limit": spec.limit,
            "description": spec.description,
            "source_label": spec.source_label,
        },
        "total": len(items),
        "in_library_count": sum(1 for item in items if item["in_library"]),
        "items": items,
    }
