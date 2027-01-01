"""API routes for per-Emby-user Douban wish list synchronization and management."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, func, not_, or_, select

from apps.api.deps import CurrentAdmin, DbSession
from internal.catalog.coordination import catalog_transaction
from internal.common.logging import redact_text
from internal.config.runtime import get_effective_settings
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    DoubanWishBinding,
    DoubanWishItem,
    MediaItem,
    MediaType,
    TaskState,
    WatchlistEntry,
)
from internal.discovery.douban import DoubanClient, normalize_douban_user_id
from internal.discovery.douban_wish import (
    _can_unsubscribe_wish_entry,
    _load_playable_media_maps,
    _preferred_media_type,
    _resolve_wish_to_tmdb,
    _wish_state_label,
    auth_incident_key,
    bind_douban_wish_tmdb,
    decrypt_binding_cookie,
    encrypt_binding_cookie,
    ensure_emby_user_bindings,
    internal_wish_collection_name,
    reconcile_douban_wish_emby_collection,
    serialize_wish_item,
    unbind_douban_wish_binding,
    wish_display_name,
)
from internal.discovery.tmdb import TMDBClient, tmdb_media_type
from internal.emby.client import EmbyClient
from internal.incidents import resolve_incident
from internal.monitoring import add_event, ensure_task_states, request_task_run
from internal.security.audit import record_audit_log
from internal.watchlist import unsubscribe

router = APIRouter(prefix="/douban-wish", tags=["douban-wish"])


class SyncRequest(BaseModel):
    emby_only: bool = False
    emby_user_id: str | None = None


class BindTmdbRequest(BaseModel):
    tmdb_id: str = Field(pattern=r"^[1-9][0-9]{0,15}$")
    media_type: Literal[MediaType.movie, MediaType.tv, MediaType.anime, MediaType.documentary]


class UpsertBindingRequest(BaseModel):
    emby_user_name: str | None = None
    douban_user_id: str | None = None
    douban_cookie: str | None = None
    clear_cookie: bool = False
    auto_subscribe: bool | None = None
    sync_removals: bool | None = None
    max_items: int | None = Field(default=None, ge=10, le=2000)
    trigger_sync: bool = False


class ValidateBindingRequest(BaseModel):
    douban_user_id: str | None = None
    douban_cookie: str | None = None
    clear_cookie: bool = False


def _json_dict(raw: str | None) -> dict:
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _empty_wish_counts() -> dict[str, int]:
    return {
        "total": 0,
        "active": 0,
        "synced": 0,
        "pending_emby": 0,
        "watching": 0,
        "unmatched": 0,
        "removed": 0,
    }


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _wish_state_exprs():
    removed = DoubanWishItem.status == "removed"
    not_removed = DoubanWishItem.status != "removed"
    has_tmdb = and_(
        DoubanWishItem.match_status == "matched",
        DoubanWishItem.tmdb_id.is_not(None),
        DoubanWishItem.tmdb_id != "",
    )
    has_media = and_(
        DoubanWishItem.media_item_id.is_not(None),
        DoubanWishItem.media_item_id != "",
    )
    in_emby = DoubanWishItem.in_emby_collection.is_(True)
    return {
        "removed": removed,
        "unmatched": and_(not_removed, not_(has_tmdb)),
        "synced": and_(not_removed, has_tmdb, has_media, in_emby),
        "pending_emby": and_(not_removed, has_tmdb, has_media, not_(in_emby)),
        "watching": and_(not_removed, has_tmdb, not_(has_media)),
    }


def _wish_count_columns():
    exprs = _wish_state_exprs()
    return (
        func.count(DoubanWishItem.id),
        func.coalesce(func.sum(case((DoubanWishItem.status == "active", 1), else_=0)), 0),
        func.coalesce(func.sum(case((exprs["synced"], 1), else_=0)), 0),
        func.coalesce(func.sum(case((exprs["pending_emby"], 1), else_=0)), 0),
        func.coalesce(func.sum(case((exprs["watching"], 1), else_=0)), 0),
        func.coalesce(func.sum(case((exprs["unmatched"], 1), else_=0)), 0),
        func.coalesce(func.sum(case((exprs["removed"], 1), else_=0)), 0),
    )


async def _aggregate_wish_counts(
    db: DbSession,
    *criteria,
    join_bound_bindings: bool = False,
) -> dict[str, int]:
    stmt = select(*_wish_count_columns()).select_from(DoubanWishItem)
    if join_bound_bindings:
        stmt = stmt.join(
            DoubanWishBinding,
            and_(
                DoubanWishItem.emby_user_id == DoubanWishBinding.emby_user_id,
                DoubanWishItem.douban_user_id == DoubanWishBinding.douban_user_id,
                DoubanWishBinding.douban_user_id.is_not(None),
                DoubanWishBinding.douban_user_id != "",
            ),
        )
    if criteria:
        stmt = stmt.where(*criteria)
    row = (await db.execute(stmt)).one()
    return {
        "total": int(row[0] or 0),
        "active": int(row[1] or 0),
        "synced": int(row[2] or 0),
        "pending_emby": int(row[3] or 0),
        "watching": int(row[4] or 0),
        "unmatched": int(row[5] or 0),
        "removed": int(row[6] or 0),
    }


async def _aggregate_wish_counts_by_binding(
    db: DbSession,
    bindings: list[DoubanWishBinding],
) -> dict[str, dict[str, int]]:
    bound = [b for b in bindings if b.douban_user_id]
    if not bound:
        return {}
    stmt = (
        select(DoubanWishBinding.emby_user_id, *_wish_count_columns())
        .select_from(DoubanWishItem)
        .join(
            DoubanWishBinding,
            and_(
                DoubanWishItem.emby_user_id == DoubanWishBinding.emby_user_id,
                DoubanWishItem.douban_user_id == DoubanWishBinding.douban_user_id,
                DoubanWishBinding.douban_user_id.is_not(None),
                DoubanWishBinding.douban_user_id != "",
            ),
        )
        .where(DoubanWishBinding.emby_user_id.in_([b.emby_user_id for b in bound]))
        .group_by(DoubanWishBinding.emby_user_id)
    )
    by_user: dict[str, dict[str, int]] = {}
    for row in (await db.execute(stmt)).all():
        by_user[str(row[0])] = {
            "total": int(row[1] or 0),
            "active": int(row[2] or 0),
            "synced": int(row[3] or 0),
            "pending_emby": int(row[4] or 0),
            "watching": int(row[5] or 0),
            "unmatched": int(row[6] or 0),
            "removed": int(row[7] or 0),
        }
    return by_user


def _count_wish_rows(rows: list[DoubanWishItem]) -> dict[str, int]:
    counts = _empty_wish_counts()
    counts["total"] = len(rows)
    for row in rows:
        state = _wish_state_label(row)
        counts[state] += 1
        if row.status == "active":
            counts["active"] += 1
    return counts


def _serialize_binding(
    binding: DoubanWishBinding,
    rows: list[DoubanWishItem] | None = None,
    *,
    display_name: str,
    is_admin: bool = False,
    counts: dict[str, int] | None = None,
) -> dict:
    summary_dict = _json_dict(getattr(binding, "last_sync_summary", None))
    resolved_counts = counts if counts is not None else _count_wish_rows(rows or [])
    return {
        "emby_user_id": binding.emby_user_id,
        "emby_user_name": binding.emby_user_name,
        "is_admin": is_admin,
        "bound": bool(binding.douban_user_id),
        "douban_user_id": binding.douban_user_id or "",
        "douban_nickname": binding.douban_nickname,
        "cookie_configured": bool(binding.douban_cookie_encrypted),
        "emby_collection_id": binding.emby_collection_id,
        "emby_collection_name": (
            binding.emby_collection_name
            or internal_wish_collection_name(display_name, binding.emby_user_name)
        ),
        "display_collection_name": display_name,
        "auto_subscribe": bool(binding.auto_subscribe),
        "sync_removals": bool(binding.sync_removals),
        "max_items": int(binding.max_items or 500),
        "last_synced_at": binding.last_synced_at,
        "last_sync_status": binding.last_sync_status,
        "last_sync_error": binding.last_sync_error,
        "last_sync_summary": summary_dict or None,
        "counts": resolved_counts,
    }


async def _retire_replaced_account_items(
    db: DbSession,
    *,
    emby_user_id: str,
    old_douban_uid: str,
    new_douban_uid: str,
) -> int:
    if not old_douban_uid or not new_douban_uid or old_douban_uid == new_douban_uid:
        return 0
    now = datetime.now(timezone.utc)
    stale_rows = list(
        (
            await db.execute(
                select(DoubanWishItem).where(
                    DoubanWishItem.emby_user_id == emby_user_id,
                    DoubanWishItem.douban_user_id == old_douban_uid,
                    DoubanWishItem.status == "active",
                )
            )
        ).scalars().all()
    )
    retired = 0
    for stale in stale_rows:
        stale.status = "removed"
        stale.removed_at = now
        stale.in_emby_collection = False
        if stale.managed_watchlist and stale.watchlist_entry_id:
            if await _can_unsubscribe_wish_entry(
                db, stale.watchlist_entry_id, excluding_wish_id=stale.id
            ):
                entry = await db.get(WatchlistEntry, stale.watchlist_entry_id)
                if entry is not None:
                    target = await db.get(CatalogTarget, entry.target_id)
                    if target is not None and target.status != CatalogTargetStatus.matched:
                        await unsubscribe(db, entry, target)
            stale.managed_watchlist = False
            stale.watchlist_entry_id = None
        retired += 1
    return retired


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


def _rows_for_binding(
    binding: DoubanWishBinding,
    all_rows: list[DoubanWishItem],
) -> list[DoubanWishItem]:
    if not binding.douban_user_id:
        return []
    return [
        row
        for row in all_rows
        if row.emby_user_id == binding.emby_user_id
        and row.douban_user_id == binding.douban_user_id
    ]


@router.get("/bindings")
async def list_douban_wish_bindings(db: DbSession, admin: CurrentAdmin):
    settings = await get_effective_settings(db)
    emby = EmbyClient(settings)
    admin_map: dict[str, bool] = {}
    if emby.enabled:
        try:
            for user in await emby.list_users():
                uid = str(user.get("id") or "").strip()
                if uid:
                    admin_map[uid] = bool(user.get("is_admin"))
        except Exception:  # noqa: BLE001
            pass

    bindings = await ensure_emby_user_bindings(
        db, settings, emby=emby, refresh_users=emby.enabled
    )
    await db.flush()

    counts_by_uid = await _aggregate_wish_counts_by_binding(db, bindings)
    display_name = wish_display_name(settings)
    serialized = [
        _serialize_binding(
            binding,
            display_name=display_name,
            is_admin=admin_map.get(binding.emby_user_id, False),
            counts=(
                counts_by_uid.get(binding.emby_user_id, _empty_wish_counts())
                if binding.douban_user_id
                else _empty_wish_counts()
            ),
        )
        for binding in bindings
    ]
    return {
        "emby_enabled": emby.enabled,
        "collection_name": display_name,
        "bindings": serialized,
        "total_users": len(serialized),
        "bound_users": sum(1 for b in serialized if b["bound"]),
    }


@router.put("/bindings/{emby_user_id}")
async def upsert_douban_wish_binding(
    emby_user_id: str,
    body: UpsertBindingRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    uid = str(emby_user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=422, detail="Emby 用户 ID 不能为空")

    settings = await get_effective_settings(db)
    emby = EmbyClient(settings)
    binding = (
        await db.execute(
            select(DoubanWishBinding).where(DoubanWishBinding.emby_user_id == uid)
        )
    ).scalar_one_or_none()
    if binding is None and emby.enabled:
        await ensure_emby_user_bindings(db, settings, emby=emby, refresh_users=True)
        binding = (
            await db.execute(
                select(DoubanWishBinding).where(DoubanWishBinding.emby_user_id == uid)
            )
        ).scalar_one_or_none()
    if binding is None:
        binding = DoubanWishBinding(
            emby_user_id=uid,
            emby_user_name=str(body.emby_user_name or uid).strip() or uid,
            auto_subscribe=True,
            sync_removals=True,
            max_items=int(settings.douban_wish_max_items or 500),
        )
        db.add(binding)
    elif body.emby_user_name is not None and body.emby_user_name.strip():
        binding.emby_user_name = body.emby_user_name.strip()

    credentials_changed = False
    if body.douban_user_id is not None:
        raw_duid = str(body.douban_user_id or "").strip()
        if not raw_duid:
            raise HTTPException(
                status_code=422,
                detail="豆瓣用户 ID 不能为空；如需解除绑定，请点击「解绑账号」",
            )
        try:
            norm_duid = normalize_douban_user_id(raw_duid)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        old_duid = str(binding.douban_user_id or "").strip()
        if old_duid and old_duid != norm_duid:
            await _retire_replaced_account_items(
                db,
                emby_user_id=uid,
                old_douban_uid=old_duid,
                new_douban_uid=norm_duid,
            )
            binding.douban_nickname = None
        if old_duid != norm_duid:
            binding.douban_user_id = norm_duid
            credentials_changed = True

    if body.clear_cookie:
        binding.douban_cookie_encrypted = None
    elif body.douban_cookie is not None and body.douban_cookie.strip():
        binding.douban_cookie_encrypted = encrypt_binding_cookie(body.douban_cookie)
        credentials_changed = True

    if body.auto_subscribe is not None:
        binding.auto_subscribe = bool(body.auto_subscribe)
    if body.sync_removals is not None:
        binding.sync_removals = bool(body.sync_removals)
    if body.max_items is not None:
        binding.max_items = int(body.max_items)

    if credentials_changed:
        binding.last_sync_error = None
        await resolve_incident(db, auth_incident_key(uid), reset_fingerprint=True)
        await resolve_incident(db, "douban:auth_failed", reset_fingerprint=True)

    await record_audit_log(
        db,
        actor=admin.username,
        action="douban_wish.binding_updated",
        detail={
            "emby_user_id": uid,
            "emby_user_name": binding.emby_user_name,
            "douban_user_id": binding.douban_user_id,
            "auto_subscribe": binding.auto_subscribe,
            "sync_removals": binding.sync_removals,
            "max_items": binding.max_items,
            "cookie_updated": bool(body.douban_cookie and body.douban_cookie.strip()),
            "cookie_cleared": bool(body.clear_cookie),
        },
    )
    await add_event(
        db,
        level="info",
        module="douban_wish",
        event_type="douban_wish.binding_updated",
        message=f"已更新 Emby 用户「{binding.emby_user_name}」的豆瓣想看绑定配置",
        detail={"emby_user_id": uid, "douban_user_id": binding.douban_user_id},
    )

    queued_sync = False
    if body.trigger_sync and binding.douban_user_id:
        await ensure_task_states(db)
        task_state = await db.get(TaskState, "douban_wish_sync")
        if task_state is not None:
            task_state.run_payload = json.dumps({"emby_user_id": uid}, ensure_ascii=False)
        await request_task_run(db, "douban_wish_sync")
        queued_sync = True

    await db.flush()
    binding_counts = (
        await _aggregate_wish_counts(
            db,
            DoubanWishItem.emby_user_id == uid,
            DoubanWishItem.douban_user_id == binding.douban_user_id,
        )
        if binding.douban_user_id
        else _empty_wish_counts()
    )
    return {
        "binding": _serialize_binding(
            binding,
            display_name=wish_display_name(settings),
            counts=binding_counts,
        ),
        "queued_sync": queued_sync,
    }


@router.delete("/bindings/{emby_user_id}")
async def delete_douban_wish_binding(
    emby_user_id: str,
    db: DbSession,
    admin: CurrentAdmin,
):
    uid = str(emby_user_id or "").strip()
    settings = await get_effective_settings(db)
    async with catalog_transaction(db):
        res = await unbind_douban_wish_binding(db, settings, uid)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("message") or "未找到该用户绑定")

    await record_audit_log(
        db,
        actor=admin.username,
        action="douban_wish.binding_removed",
        detail={
            "emby_user_id": uid,
            "emby_user_name": res.get("emby_user_name"),
            "unsubscribed": res.get("unsubscribed", 0),
        },
    )
    await add_event(
        db,
        level="info",
        module="douban_wish",
        event_type="douban_wish.binding_removed",
        message=str(res.get("message") or f"已解绑 Emby 用户 {uid} 的豆瓣账号"),
        detail={"emby_user_id": uid},
    )
    await db.flush()
    return res


@router.post("/bindings/{emby_user_id}/validate")
async def validate_douban_wish_binding(
    emby_user_id: str,
    body: ValidateBindingRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    uid = str(emby_user_id or "").strip()
    settings = await get_effective_settings(db)
    binding = (
        await db.execute(
            select(DoubanWishBinding).where(DoubanWishBinding.emby_user_id == uid)
        )
    ).scalar_one_or_none()

    raw_duid = (
        str(body.douban_user_id).strip()
        if body.douban_user_id is not None and str(body.douban_user_id).strip()
        else str(binding.douban_user_id or "").strip() if binding else ""
    )
    if not raw_duid:
        return {"ok": False, "message": "请先填写豆瓣用户 ID 或个人主页链接"}
    try:
        duid = normalize_douban_user_id(raw_duid)
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}

    if body.clear_cookie:
        cookie = ""
    elif body.douban_cookie is not None and body.douban_cookie.strip():
        cookie = body.douban_cookie.strip()
    else:
        cookie = decrypt_binding_cookie(binding)

    try:
        douban = DoubanClient(settings)
        fetched = await douban.user_wish_list(duid, cookie=cookie, limit=50)
        channel_labels = {
            "rexxar_cookie": "Rexxar（带 Cookie）",
            "rexxar_public": "Rexxar（公开）",
            "web_html": "网页端",
            "rss": "公开 RSS（仅最近动态）",
        }
        channel_text = channel_labels.get(fetched.channel, fetched.channel)
        count_text = f"{fetched.total} 部" if fetched.total is not None else f"{len(fetched.items)} 部"
        parts = [f"豆瓣想看连通正常（{channel_text}，检测到 {count_text} 想看）"]
        if fetched.warnings:
            parts.append(fetched.warnings[0])
        return {
            "ok": True,
            "channel": fetched.channel,
            "total": fetched.total if fetched.total is not None else len(fetched.items),
            "message": "；".join(parts),
        }
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
            msg = f"上游返回 HTTP {exc.response.status_code}"
        elif isinstance(exc, httpx.RequestError):
            msg = f"网络请求失败（{type(exc).__name__}）"
        else:
            msg = redact_text(str(exc))[:300] or type(exc).__name__
        return {"ok": False, "message": msg}


@router.get("/summary")
async def douban_wish_summary(
    db: DbSession,
    admin: CurrentAdmin,
    emby_user_id: str | None = Query(default=None),
):
    settings = await get_effective_settings(db)
    await ensure_task_states(db)
    task = await db.get(TaskState, "douban_wish_sync")
    display_name = wish_display_name(settings)
    emby = EmbyClient(settings)
    bindings = await ensure_emby_user_bindings(
        db, settings, emby=emby, refresh_users=emby.enabled
    )
    await db.flush()

    target_uid = str(emby_user_id or "").strip()
    detail = _json_dict(task.result_detail if task else None)
    task_payload = (
        {
            "enabled": not task.paused,
            "status": task.status,
            "phase": task.phase,
            "last_error": task.last_error,
            "last_finished_at": task.last_finished_at,
            "next_run_at": task.next_run_at,
            "result": (
                {k: v for k, v in detail.items() if not str(k).startswith("_")}
                if detail
                else None
            ),
        }
        if task
        else None
    )

    if target_uid:
        binding = next((b for b in bindings if b.emby_user_id == target_uid), None)
        if binding is None:
            raise HTTPException(status_code=404, detail="未找到对应的 Emby 用户")
        counts = (
            await _aggregate_wish_counts(
                db,
                DoubanWishItem.emby_user_id == binding.emby_user_id,
                DoubanWishItem.douban_user_id == binding.douban_user_id,
            )
            if binding.douban_user_id
            else _empty_wish_counts()
        )
        return {
            "configured": bool(binding.douban_user_id),
            "multi_user_mode": True,
            "bindings_count": len(bindings),
            "bound_count": sum(1 for b in bindings if b.douban_user_id),
            "emby_user_id": binding.emby_user_id,
            "emby_user_name": binding.emby_user_name,
            "douban_user_id": binding.douban_user_id or "",
            "douban_nickname": binding.douban_nickname,
            "cookie_configured": bool(binding.douban_cookie_encrypted),
            "collection_name": display_name,
            "emby_collection_id": binding.emby_collection_id,
            "emby_collection_name": (
                binding.emby_collection_name
                or internal_wish_collection_name(display_name, binding.emby_user_name)
            ),
            "auto_subscribe": bool(binding.auto_subscribe),
            "sync_removals": bool(binding.sync_removals),
            "max_items": int(binding.max_items or 500),
            "last_synced_at": binding.last_synced_at,
            "last_sync_status": binding.last_sync_status,
            "last_sync_error": binding.last_sync_error,
            "counts": counts,
            "task": task_payload,
        }

    # Multi-user aggregate view when bindings exist (keeps legacy keys for compatibility).
    if bindings:
        bound_bindings = [b for b in bindings if b.douban_user_id]
        counts = (
            await _aggregate_wish_counts(db, join_bound_bindings=True)
            if bound_bindings
            else _empty_wish_counts()
        )
        primary = bound_bindings[0] if bound_bindings else bindings[0]
        return {
            "configured": bool(bound_bindings),
            "multi_user_mode": True,
            "bindings_count": len(bindings),
            "bound_count": len(bound_bindings),
            "douban_user_id": primary.douban_user_id or "",
            "douban_nickname": primary.douban_nickname,
            "cookie_configured": any(bool(b.douban_cookie_encrypted) for b in bound_bindings),
            "collection_name": display_name,
            "emby_user_id": primary.emby_user_id,
            "emby_user_name": primary.emby_user_name,
            "auto_subscribe": bool(primary.auto_subscribe),
            "sync_removals": bool(primary.sync_removals),
            "counts": counts,
            "task": task_payload,
        }

    # Legacy single-user fallback when Emby has no discovered users yet.
    raw_uid = str(settings.douban_user_id or "").strip()
    uid = ""
    if raw_uid:
        try:
            uid = normalize_douban_user_id(raw_uid)
        except ValueError:
            uid = raw_uid

    counts = (
        await _aggregate_wish_counts(db, DoubanWishItem.douban_user_id == uid)
        if uid
        else _empty_wish_counts()
    )
    return {
        "configured": bool(uid),
        "multi_user_mode": False,
        "bindings_count": 0,
        "bound_count": 1 if uid else 0,
        "douban_user_id": uid,
        "cookie_configured": bool(settings.douban_cookie),
        "collection_name": display_name,
        "emby_user_id": settings.douban_wish_emby_user_id,
        "auto_subscribe": bool(settings.douban_wish_auto_subscribe),
        "sync_removals": bool(settings.douban_wish_sync_removals),
        "counts": counts,
        "task": task_payload,
    }


@router.get("/items")
async def list_douban_wish_items(
    db: DbSession,
    admin: CurrentAdmin,
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
    status: Literal["all", "synced", "pending_emby", "watching", "unmatched", "removed"] = "all",
    query: str = "",
    emby_user_id: str | None = Query(default=None),
):
    settings = await get_effective_settings(db)
    target_uid = str(emby_user_id or "").strip()

    criteria = []
    join_bound_bindings = False
    if target_uid:
        binding = (
            await db.execute(
                select(DoubanWishBinding).where(DoubanWishBinding.emby_user_id == target_uid)
            )
        ).scalar_one_or_none()
        if binding is None or not binding.douban_user_id:
            return {"items": [], "total": 0}
        criteria.extend(
            [
                DoubanWishItem.emby_user_id == binding.emby_user_id,
                DoubanWishItem.douban_user_id == binding.douban_user_id,
            ]
        )
    else:
        has_bound_binding = await db.scalar(
            select(DoubanWishBinding.id)
            .where(
                DoubanWishBinding.douban_user_id.is_not(None),
                DoubanWishBinding.douban_user_id != "",
            )
            .limit(1)
        )
        if has_bound_binding is not None:
            join_bound_bindings = True
        else:
            raw_uid = str(settings.douban_user_id or "").strip()
            if not raw_uid:
                return {"items": [], "total": 0}
            try:
                uid = normalize_douban_user_id(raw_uid)
            except ValueError:
                uid = raw_uid
            criteria.append(DoubanWishItem.douban_user_id == uid)

    if status != "all":
        criteria.append(_wish_state_exprs()[status])

    keyword = query.strip()
    if keyword:
        pattern = f"%{_escape_like(keyword)}%"
        criteria.append(
            or_(
                DoubanWishItem.title.ilike(pattern, escape="\\"),
                DoubanWishItem.original_title.ilike(pattern, escape="\\"),
                DoubanWishItem.douban_id.ilike(pattern, escape="\\"),
                DoubanWishItem.tmdb_id.ilike(pattern, escape="\\"),
            )
        )

    count_stmt = select(func.count(DoubanWishItem.id)).select_from(DoubanWishItem)
    list_stmt = select(DoubanWishItem)
    if join_bound_bindings:
        join_cond = and_(
            DoubanWishItem.emby_user_id == DoubanWishBinding.emby_user_id,
            DoubanWishItem.douban_user_id == DoubanWishBinding.douban_user_id,
            DoubanWishBinding.douban_user_id.is_not(None),
            DoubanWishBinding.douban_user_id != "",
        )
        count_stmt = count_stmt.join(DoubanWishBinding, join_cond)
        list_stmt = list_stmt.join(DoubanWishBinding, join_cond)

    if criteria:
        count_stmt = count_stmt.where(*criteria)
        list_stmt = list_stmt.where(*criteria)

    total = int((await db.execute(count_stmt)).scalar() or 0)
    page_rows = list(
        (
            await db.execute(
                list_stmt.order_by(
                    DoubanWishItem.wish_at.desc().nullslast(),
                    DoubanWishItem.created_at.desc(),
                    DoubanWishItem.id.asc(),
                )
                .offset(offset)
                .limit(limit)
            )
        ).scalars().all()
    )
    items = await _serialize_rows(db, page_rows)
    return {"items": items, "total": total}


@router.post("/sync")
async def trigger_douban_wish_sync(
    body: SyncRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    settings = await get_effective_settings(db)
    emby = EmbyClient(settings)
    bindings = await ensure_emby_user_bindings(
        db, settings, emby=emby, refresh_users=emby.enabled
    )
    await db.flush()

    target_uid = str(body.emby_user_id or "").strip() or None
    target_binding = (
        next((b for b in bindings if b.emby_user_id == target_uid), None)
        if target_uid
        else None
    )

    if target_uid:
        if target_binding is None:
            raise HTTPException(status_code=404, detail="未找到指定的 Emby 用户绑定")
        if not body.emby_only and not target_binding.douban_user_id:
            raise HTTPException(
                status_code=409,
                detail=f"Emby 用户「{target_binding.emby_user_name}」尚未绑定豆瓣账号，请先扫码或手动填写豆瓣 ID",
            )
    else:
        has_bound = any(bool(b.douban_user_id) for b in bindings) or bool(
            str(settings.douban_user_id or "").strip()
        )
        if not has_bound and not (body.emby_only and emby.enabled and bindings):
            raise HTTPException(
                status_code=409,
                detail="请先在「豆瓣想看」页面为 Emby 用户绑定豆瓣账号",
            )

    if body.emby_only:
        async with catalog_transaction(db):
            res = await reconcile_douban_wish_emby_collection(
                db,
                settings,
                only_if_dirty=False,
                notify_new_ready=False,
                emby_user_id=target_uid,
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
            detail={"emby_user_id": target_uid} if target_uid else {},
        )
        await db.flush()
        return {"mode": "emby_only", **res}

    await ensure_task_states(db)
    task_state = await db.get(TaskState, "douban_wish_sync")
    if task_state is not None:
        task_state.run_payload = (
            json.dumps({"emby_user_id": target_uid}, ensure_ascii=False)
            if target_uid
            else None
        )
    state = await request_task_run(db, "douban_wish_sync")
    scope_text = (
        f"（仅同步 {target_binding.emby_user_name}）"
        if target_binding is not None
        else "（全部成员）"
    )
    await add_event(
        db,
        level="info",
        module="douban_wish",
        event_type="task.run",
        task_key="douban_wish_sync",
        message=f"已手动触发豆瓣想看同步任务{scope_text}",
        detail={"emby_user_id": target_uid} if target_uid else {},
    )
    await db.flush()
    return {
        "mode": "full",
        "ok": True,
        "status": state.status,
        "emby_user_id": target_uid,
        "message": f"已提交豆瓣想看同步任务{scope_text}，后台正在处理",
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

    cookie = settings.douban_cookie
    if wish.emby_user_id:
        binding = (
            await db.execute(
                select(DoubanWishBinding).where(
                    DoubanWishBinding.emby_user_id == wish.emby_user_id
                )
            )
        ).scalar_one_or_none()
        binding_cookie = decrypt_binding_cookie(binding)
        if binding_cookie:
            cookie = binding_cookie

    douban = DoubanClient(settings)
    matched, inferred_type, err = await _resolve_wish_to_tmdb(
        tmdb,
        douban,
        wish,
        cookie=cookie,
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
