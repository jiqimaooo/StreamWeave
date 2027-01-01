"""API routes for personal Douban wish list synchronization and management."""

from __future__ import annotations

import json
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from apps.api.deps import CurrentAdmin, DbSession
from internal.catalog.coordination import catalog_transaction
from internal.config.runtime import get_effective_settings
from internal.db.models import (
    CatalogTarget,
    DoubanWishItem,
    MediaItem,
    MediaType,
    TaskState,
    WatchlistEntry,
)
from internal.discovery.douban import DoubanClient, normalize_douban_user_id
from internal.discovery.douban_wish import (
    _load_playable_media_maps,
    _preferred_media_type,
    _refresh_local_media_links,
    _resolve_wish_to_tmdb,
    _wish_state_label,
    bind_douban_wish_tmdb,
    reconcile_douban_wish_emby_collection,
    serialize_wish_item,
)
from internal.discovery.tmdb import TMDBClient, tmdb_media_type
from internal.monitoring import add_event, ensure_task_states, request_task_run

router = APIRouter(prefix="/douban-wish", tags=["douban-wish"])


class SyncRequest(BaseModel):
    emby_only: bool = False


class BindTmdbRequest(BaseModel):
    tmdb_id: str = Field(pattern=r"^[1-9][0-9]{0,15}$")
    media_type: Literal[MediaType.movie, MediaType.tv, MediaType.anime, MediaType.documentary]


def _json_dict(raw: str | None) -> dict:
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


async def _serialize_rows(db: DbSession, rows: list[DoubanWishItem]) -> list[dict]:
    if not rows:
        return []
    media_ids = {row.media_item_id for row in rows if row.media_item_id}
    watch_ids = {row.watchlist_entry_id for row in rows if row.watchlist_entry_id}
    media_map: dict[str, MediaItem] = {}
    if media_ids:
        media_map = {
            item.id: item
            for item in (
                await db.execute(select(MediaItem).where(MediaItem.id.in_(media_ids)))
            ).scalars().all()
        }
    watch_map: dict[str, WatchlistEntry] = {}
    target_map: dict[str, CatalogTarget] = {}
    if watch_ids:
        watch_rows = (
            await db.execute(
                select(WatchlistEntry, CatalogTarget)
                .join(CatalogTarget, WatchlistEntry.target_id == CatalogTarget.id)
                .where(WatchlistEntry.id.in_(watch_ids))
            )
        ).all()
        for entry, target in watch_rows:
            watch_map[entry.id] = entry
            target_map[entry.id] = target
    return [
        serialize_wish_item(
            row,
            media_item=media_map.get(row.media_item_id or ""),
            watchlist_entry=watch_map.get(row.watchlist_entry_id or ""),
            target=target_map.get(row.watchlist_entry_id or ""),
        )
        for row in rows
    ]


@router.get("/summary")
async def douban_wish_summary(db: DbSession, admin: CurrentAdmin):
    settings = await get_effective_settings(db)
    await ensure_task_states(db)
    task = await db.get(TaskState, "douban_wish_sync")
    raw_uid = str(settings.douban_user_id or "").strip()
    uid = ""
    if raw_uid:
        try:
            uid = normalize_douban_user_id(raw_uid)
        except ValueError:
            uid = raw_uid

    rows: list[DoubanWishItem] = []
    if uid:
        rows = list(
            (
                await db.execute(
                    select(DoubanWishItem).where(DoubanWishItem.douban_user_id == uid)
                )
            ).scalars().all()
        )

    counts = {
        "total": len(rows),
        "active": 0,
        "synced": 0,
        "pending_emby": 0,
        "watching": 0,
        "unmatched": 0,
        "removed": 0,
    }
    for row in rows:
        state = _wish_state_label(row)
        counts[state] += 1
        if row.status == "active":
            counts["active"] += 1

    detail = _json_dict(task.result_detail if task else None)
    return {
        "configured": bool(uid),
        "douban_user_id": uid,
        "cookie_configured": bool(settings.douban_cookie),
        "collection_name": str(settings.douban_wish_collection_name or "").strip() or "豆瓣想看",
        "emby_user_id": settings.douban_wish_emby_user_id,
        "auto_subscribe": bool(settings.douban_wish_auto_subscribe),
        "sync_removals": bool(settings.douban_wish_sync_removals),
        "counts": counts,
        "task": (
            {
                "enabled": not task.paused,
                "status": task.status,
                "phase": task.phase,
                "last_error": task.last_error,
                "last_finished_at": task.last_finished_at,
                "next_run_at": task.next_run_at,
                "result": {k: v for k, v in detail.items() if not str(k).startswith("_")} if detail else None,
            }
            if task
            else None
        ),
    }


@router.get("/items")
async def list_douban_wish_items(
    db: DbSession,
    admin: CurrentAdmin,
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
    status: Literal["all", "synced", "pending_emby", "watching", "unmatched", "removed"] = "all",
    query: str = "",
):
    settings = await get_effective_settings(db)
    raw_uid = str(settings.douban_user_id or "").strip()
    if not raw_uid:
        return {"items": [], "total": 0}
    try:
        uid = normalize_douban_user_id(raw_uid)
    except ValueError:
        uid = raw_uid

    rows = list(
        (
            await db.execute(
                select(DoubanWishItem)
                .where(DoubanWishItem.douban_user_id == uid)
                .order_by(DoubanWishItem.wish_at.desc().nullslast(), DoubanWishItem.created_at.desc())
            )
        ).scalars().all()
    )
    keyword = query.strip().lower()
    filtered: list[DoubanWishItem] = []
    for row in rows:
        state = _wish_state_label(row)
        if status != "all" and state != status:
            continue
        if keyword:
            haystack = " ".join(
                str(part or "").lower()
                for part in (row.title, row.original_title, row.douban_id, row.tmdb_id)
            )
            if keyword not in haystack:
                continue
        filtered.append(row)

    total = len(filtered)
    page_rows = filtered[offset : offset + limit]
    items = await _serialize_rows(db, page_rows)
    return {"items": items, "total": total}


@router.post("/sync")
async def trigger_douban_wish_sync(
    body: SyncRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    settings = await get_effective_settings(db)
    if not str(settings.douban_user_id or "").strip():
        raise HTTPException(status_code=409, detail="请先在「系统设置 → 豆瓣想看」配置豆瓣用户 ID")
    if body.emby_only:
        async with catalog_transaction(db):
            res = await reconcile_douban_wish_emby_collection(
                db,
                settings,
                only_if_dirty=False,
                notify_new_ready=False,
            )
        if not res.get("ok") and not res.get("skipped"):
            raise HTTPException(status_code=502, detail=res.get("message") or "Emby 合集同步失败")
        await add_event(
            db,
            level="info",
            module="douban_wish",
            event_type="douban_wish.emby_reconciled",
            task_key="douban_wish_sync",
            message=str(res.get("message") or "已手动同步 Emby 豆瓣想看合集"),
        )
        await db.flush()
        return {"mode": "emby_only", **res}

    await ensure_task_states(db)
    state = await request_task_run(db, "douban_wish_sync")
    await add_event(
        db,
        level="info",
        module="douban_wish",
        event_type="task.run",
        task_key="douban_wish_sync",
        message="已手动触发豆瓣想看同步任务",
    )
    await db.flush()
    return {
        "mode": "full",
        "ok": True,
        "status": state.status,
        "message": "已提交豆瓣想看同步任务，后台正在处理",
    }


@router.post("/items/{item_id}/bind-tmdb")
async def bind_wish_item_tmdb(
    item_id: str,
    body: BindTmdbRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    settings = await get_effective_settings(db)
    wish = await db.get(DoubanWishItem, item_id)
    if wish is None:
        raise HTTPException(status_code=404, detail="豆瓣想看条目不存在")
    client = TMDBClient(settings)
    if not client.configured:
        raise HTTPException(status_code=409, detail="请先在系统设置中配置 TMDB 凭据")
    try:
        details = await client.details(tmdb_media_type(body.media_type), body.tmdb_id)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=422 if exc.response.status_code == 404 else 502,
            detail="TMDB 身份不存在" if exc.response.status_code == 404 else "TMDB 暂时不可用，请稍后重试",
        ) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="TMDB 暂时不可用，请稍后重试") from exc

    if str(details.get("id") or "") != body.tmdb_id:
        raise HTTPException(status_code=422, detail="TMDB 返回了不一致的影视身份")

    async with catalog_transaction(db):
        outcome = await bind_douban_wish_tmdb(
            db,
            settings,
            wish,
            tmdb_id=body.tmdb_id,
            media_type=body.media_type,
            details=details,
        )
    serialized = (await _serialize_rows(db, [wish]))[0]
    return {"item": serialized, "emby": outcome.get("emby")}


@router.post("/items/{item_id}/retry-match")
async def retry_wish_item_match(
    item_id: str,
    db: DbSession,
    admin: CurrentAdmin,
):
    settings = await get_effective_settings(db)
    wish = await db.get(DoubanWishItem, item_id)
    if wish is None:
        raise HTTPException(status_code=404, detail="豆瓣想看条目不存在")
    tmdb = TMDBClient(settings)
    if not tmdb.configured:
        raise HTTPException(status_code=409, detail="请先在系统设置中配置 TMDB 凭据")
    douban = DoubanClient(settings)
    matched, inferred_type, err = await _resolve_wish_to_tmdb(
        tmdb,
        douban,
        wish,
        cookie=settings.douban_cookie,
    )
    async with catalog_transaction(db):
        if inferred_type in {"movie", "tv"} and wish.douban_type == "unknown":
            wish.douban_type = inferred_type
        if not matched:
            wish.match_status = "unmatched"
            wish.match_error = err or "未找到匹配的 TMDB 条目"
            wish.next_match_at = None
            await db.flush()
            serialized = (await _serialize_rows(db, [wish]))[0]
            return {"matched": False, "item": serialized}

        playable_by_id, playable_by_tmdb = await _load_playable_media_maps(db)
        preferred_type = await _preferred_media_type(
            db,
            tmdb_kind=str(matched["media_type"]),
            tmdb_id=str(matched["tmdb_id"]),
            playable_by_tmdb=playable_by_tmdb,
        )
        details: dict = {"title": wish.title, "name": wish.title}
        if wish.year:
            details["release_date"] = f"{wish.year}-01-01"
            details["first_air_date"] = f"{wish.year}-01-01"
        try:
            fetched_details = await tmdb.details(
                tmdb_media_type(preferred_type), str(matched["tmdb_id"])
            )
            if isinstance(fetched_details, dict) and fetched_details:
                details = fetched_details
        except httpx.HTTPError:
            pass
        outcome = await bind_douban_wish_tmdb(
            db,
            settings,
            wish,
            tmdb_id=str(matched["tmdb_id"]),
            media_type=preferred_type,
            details=details,
        )
    serialized = (await _serialize_rows(db, [wish]))[0]
    return {"matched": True, "item": serialized, "emby": outcome.get("emby")}
