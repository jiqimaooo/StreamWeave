from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, not_, or_, select

from apps.api.deps import AppSettings, CurrentAdmin, DbSession
from internal.catalog.coordination import catalog_transaction
from internal.db.models import CatalogTarget, CatalogTargetStatus, MediaType, TaskState, WatchlistEntry
from internal.discovery.tmdb import TMDBClient, tmdb_media_type
from internal.watchlist import request_search, subscribe, unsubscribe, watchlist_payload

router = APIRouter(prefix="/watchlist", tags=["watchlist"])


class SubscribeRequest(BaseModel):
    tmdb_id: str = Field(pattern=r"^[1-9][0-9]{0,15}$")
    media_type: Literal[MediaType.movie, MediaType.tv, MediaType.anime]


async def _entry(db, entry_id: str):
    row = (await db.execute(select(WatchlistEntry, CatalogTarget).join(
        CatalogTarget, WatchlistEntry.target_id == CatalogTarget.id,
    ).where(WatchlistEntry.id == entry_id))).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="找资源清单条目不存在")
    return row


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@router.get("")
async def list_watchlist(
    db: DbSession,
    admin: CurrentAdmin,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    status: Literal["all", "waiting", "found", "paused", "stopped"] = "all",
    query: str = "",
):
    found_cond = and_(
        CatalogTarget.status == CatalogTargetStatus.matched,
        CatalogTarget.matched_media_item_id.is_not(None),
        CatalogTarget.matched_media_item_id != "",
    )
    stopped_cond = CatalogTarget.status == CatalogTargetStatus.skipped
    criteria = []
    if status == "paused":
        criteria.append(WatchlistEntry.paused.is_(True))
    elif status == "found":
        criteria.extend([WatchlistEntry.paused.is_(False), found_cond])
    elif status == "stopped":
        criteria.extend([WatchlistEntry.paused.is_(False), not_(found_cond), stopped_cond])
    elif status == "waiting":
        criteria.extend(
            [WatchlistEntry.paused.is_(False), not_(found_cond), not_(stopped_cond)]
        )

    keyword = query.strip().lower()
    if keyword:
        pattern = f"%{_escape_like(keyword)}%"
        criteria.append(
            or_(
                CatalogTarget.title.ilike(pattern, escape="\\"),
                func.lower(CatalogTarget.tmdb_id) == keyword,
            )
        )

    base = (
        select(WatchlistEntry, CatalogTarget)
        .join(CatalogTarget, WatchlistEntry.target_id == CatalogTarget.id)
        .where(*criteria)
    )
    total = int(
        (
            await db.execute(
                select(func.count())
                .select_from(WatchlistEntry)
                .join(CatalogTarget, WatchlistEntry.target_id == CatalogTarget.id)
                .where(*criteria)
            )
        ).scalar()
        or 0
    )
    rows = (
        await db.execute(
            base.order_by(WatchlistEntry.created_at.desc(), WatchlistEntry.id.asc())
            .offset(offset)
            .limit(limit)
        )
    ).all()
    page = [watchlist_payload(entry, target) for entry, target in rows]
    # Subscriptions are driven continuously by watchlist_maintenance_loop via the
    # manual-run path regardless of internal catalog_supplement's schedule state.
    return {"items": page, "total": total, "supplement_paused": False}


@router.get("/search-tmdb")
async def search_tmdb_for_watchlist(
    settings: AppSettings,
    admin: CurrentAdmin,
    query: str = Query(..., min_length=1, max_length=200),
    media_type: Literal["movie", "tv", "anime"] = "movie",
):
    client = TMDBClient(settings)
    if not client.configured:
        raise HTTPException(status_code=409, detail="请先在系统设置中配置 TMDB 凭据")
    tmdb_type = tmdb_media_type(MediaType(media_type))
    try:
        raw = await client.search(tmdb_type, query.strip())
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="TMDB 搜索暂时不可用，请稍后重试") from exc
    candidates = []
    for row in raw[:12]:
        date_str = str(row.get("release_date") or row.get("first_air_date") or "")
        year = int(date_str[:4]) if len(date_str) >= 4 and date_str[:4].isdigit() else None
        candidates.append(
            {
                "tmdb_id": str(row.get("id") or ""),
                "media_type": media_type,
                "title": str(row.get("title") or row.get("name") or "未命名"),
                "original_title": str(row.get("original_title") or row.get("original_name") or "") or None,
                "year": year,
                "overview": str(row.get("overview") or "")[:240] or None,
                "poster_path": row.get("poster_path"),
            }
        )
    return {"items": [c for c in candidates if c["tmdb_id"]]}


@router.post("")
async def add_watchlist(body: SubscribeRequest, db: DbSession, settings: AppSettings, admin: CurrentAdmin):
    client = TMDBClient(settings)
    if not client.configured:
        raise HTTPException(status_code=409, detail="请先配置 TMDB，清单必须绑定明确的影视身份")
    try:
        details = await client.details(tmdb_media_type(body.media_type), body.tmdb_id)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=422 if exc.response.status_code == 404 else 502,
                            detail="TMDB 身份不存在" if exc.response.status_code == 404 else "TMDB 暂时不可用，请稍后重试") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="TMDB 暂时不可用，请稍后重试") from exc
    if str(details.get("id") or "") != body.tmdb_id:
        raise HTTPException(status_code=422, detail="TMDB 返回了不一致的影视身份")
    async with catalog_transaction(db):
        try:
            entry, target = await subscribe(db, tmdb_id=body.tmdb_id, media_type=body.media_type, details=details)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return watchlist_payload(entry, target)


@router.post("/{entry_id}/pause")
async def pause_watchlist(entry_id: str, db: DbSession, admin: CurrentAdmin):
    async with catalog_transaction(db):
        entry, target = await _entry(db, entry_id)
        entry.paused = True
        return watchlist_payload(entry, target)


@router.post("/{entry_id}/resume")
async def resume_watchlist(entry_id: str, db: DbSession, admin: CurrentAdmin):
    async with catalog_transaction(db):
        entry, target = await _entry(db, entry_id)
        entry.paused = False
        if target.status != CatalogTargetStatus.matched:
            from internal.incidents import resolve_incident
            await resolve_incident(db, f"catalog_failure:{target.id}", reset_fingerprint=True)
            target.status = CatalogTargetStatus.pending
            target.next_search_at = datetime.now(timezone.utc)
        return watchlist_payload(entry, target)


@router.post("/{entry_id}/search-now")
async def search_watchlist(entry_id: str, db: DbSession, admin: CurrentAdmin):
    async with catalog_transaction(db):
        entry, target = await _entry(db, entry_id)
        try:
            await request_search(db, entry, target)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return watchlist_payload(entry, target)


@router.delete("/{entry_id}")
async def remove_watchlist(entry_id: str, db: DbSession, admin: CurrentAdmin):
    async with catalog_transaction(db):
        entry, target = await _entry(db, entry_id)
        await unsubscribe(db, entry, target)
    return {"removed": True}
