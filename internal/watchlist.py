"""Persistent subscriptions sharing the catalog's existing retry schedule."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.db.models import (
    CatalogTarget, CatalogTargetStatus, ItemStatus, MediaFile, MediaItem, MediaSource, MediaType,
    SourceStatus, TaskState, WatchlistEntry,
)


def watchlist_payload(entry: WatchlistEntry, target: CatalogTarget) -> dict:
    found = target.status == CatalogTargetStatus.matched and bool(target.matched_media_item_id)
    payload = {
        "id": entry.id, "target_id": target.id, "tmdb_id": target.tmdb_id,
        "media_type": target.media_type.value, "title": target.title,
        "year": target.year, "paused": entry.paused,
        "status": (
            "paused"
            if entry.paused
            else "found"
            if found
            else "stopped"
            if target.status == CatalogTargetStatus.skipped
            else "waiting"
        ),
        "search_attempts": target.search_attempts,
        "last_searched_at": target.last_searched_at,
        "next_search_at": target.next_search_at,
        "matched_media_item_id": target.matched_media_item_id if found else None,
        "created_at": entry.created_at,
    }
    for name in ("last_searched_at", "next_search_at", "created_at"):
        value = payload[name]
        if value is not None and value.tzinfo is None:
            payload[name] = value.replace(tzinfo=timezone.utc)
    return payload


async def subscribe(
    session: AsyncSession, *, tmdb_id: str, media_type: MediaType, details: dict,
) -> tuple[WatchlistEntry, CatalogTarget]:
    """Caller serializes catalog writes. Existing catalog data is never removed."""
    target = (await session.execute(select(CatalogTarget).where(
        CatalogTarget.tmdb_id == tmdb_id, CatalogTarget.media_type == media_type,
    ))).scalar_one_or_none()
    if target is None:
        title = str(details.get("title") or details.get("name") or "").strip()
        if not title:
            raise ValueError("TMDB 没有返回有效标题")
        date_text = str(details.get("release_date") or details.get("first_air_date") or "")
        year = int(date_text[:4]) if date_text[:4].isdigit() else None
        existing = (await session.execute(select(MediaItem).where(
            MediaItem.tmdb_id == tmdb_id, MediaItem.media_type == media_type,
            MediaItem.status == ItemStatus.active,
        ).order_by(MediaItem.created_at).limit(1))).scalar_one_or_none()
        if existing and not await has_playable_resource(session, existing.id):
            existing = None
        target = CatalogTarget(
            source="watchlist", title=title, year=year, tmdb_id=tmdb_id,
            media_type=media_type,
            status=CatalogTargetStatus.matched if existing else CatalogTargetStatus.pending,
            matched_media_item_id=existing.id if existing else None,
            next_search_at=None if existing else datetime.now(timezone.utc),
        )
        session.add(target)
        await session.flush()
    entry = (await session.execute(select(WatchlistEntry).where(
        WatchlistEntry.target_id == target.id,
    ))).scalar_one_or_none()
    if target.status == CatalogTargetStatus.matched and target.matched_media_item_id:
        if not await has_playable_resource(session, target.matched_media_item_id):
            target.status, target.next_search_at = CatalogTargetStatus.pending, datetime.now(timezone.utc)
    if entry is None:
        entry = WatchlistEntry(target_id=target.id, paused=False)
        session.add(entry)
        if target.status == CatalogTargetStatus.skipped or (
            target.source == "watchlist" and target.status == CatalogTargetStatus.not_found
        ):
            target.status = CatalogTargetStatus.pending
            target.next_search_at = datetime.now(timezone.utc)
        await session.flush()
    return entry, target


async def has_playable_resource(session: AsyncSession, item_id: str) -> bool:
    return bool((await session.execute(select(MediaFile.id).join(
        MediaSource, MediaSource.media_file_id == MediaFile.id,
    ).join(MediaItem, MediaItem.id == MediaFile.media_item_id).where(
            MediaItem.status == ItemStatus.active, MediaFile.media_item_id == item_id, MediaFile.status == ItemStatus.active,
            MediaSource.status == SourceStatus.available, MediaSource.share_file_id.is_not(None),
            MediaSource.share_file_id != "").limit(1))).scalar_one_or_none())


async def request_search(session: AsyncSession, entry: WatchlistEntry, target: CatalogTarget) -> None:
    if target.status == CatalogTargetStatus.matched and target.matched_media_item_id:
        if await has_playable_resource(session, target.matched_media_item_id):
            raise ValueError("已找到资源，请在媒体详情中使用资源替换")
        entry.last_notified_item_id = None
    from internal.monitoring import ensure_task_states
    from internal.incidents import resolve_incident

    await resolve_incident(session, f"catalog_failure:{target.id}", reset_fingerprint=True)
    await ensure_task_states(session)
    task = await session.get(TaskState, "catalog_supplement")
    assert task is not None
    entry.paused = False
    target.status = CatalogTargetStatus.pending
    target.next_search_at = datetime.now(timezone.utc)
    # The worker's manual-run path works even when its automatic schedule is paused.
    task.run_requested = True
    task.cancel_requested = False
    entry.last_requested_at = datetime.now(timezone.utc)
    await session.flush()


async def unsubscribe(session: AsyncSession, entry: WatchlistEntry, target: CatalogTarget) -> None:
    # Stop requests created solely for this list, but keep the metadata/history and
    # never delete a catalog target or a published media item.
    from internal.incidents import resolve_incident

    if target.source == "watchlist" and target.status != CatalogTargetStatus.matched:
        target.status = CatalogTargetStatus.skipped
        target.next_search_at = None
    await resolve_incident(session, f"watchlist:{entry.id}", reset_fingerprint=True)
    await session.delete(entry)
    await session.flush()


async def sync_watchlist(session: AsyncSession) -> int:
    """Emit once when an active subscription becomes available."""
    from internal.incidents import record_incident, resolve_incident

    rows = (await session.execute(select(WatchlistEntry, CatalogTarget).join(
        CatalogTarget, WatchlistEntry.target_id == CatalogTarget.id,
    ).where(WatchlistEntry.paused.is_(False)))).all()
    count = 0
    now = datetime.now(timezone.utc)
    due_entries = []
    for entry, target in rows:
        if target.status == CatalogTargetStatus.matched and target.matched_media_item_id:
            if not await has_playable_resource(session, target.matched_media_item_id):
                target.status, target.next_search_at = CatalogTargetStatus.pending, now
                entry.last_notified_item_id = None
                await resolve_incident(session, f"watchlist:{entry.id}", reset_fingerprint=True)
        if target.status != CatalogTargetStatus.matched or not target.matched_media_item_id:
            due = target.next_search_at
            requested = entry.last_requested_at
            if due and due.tzinfo is None:
                due = due.replace(tzinfo=timezone.utc)
            if requested and requested.tzinfo is None:
                requested = requested.replace(tzinfo=timezone.utc)
            if (target.status in {CatalogTargetStatus.pending, CatalogTargetStatus.not_found}
                    and (due is None or due <= now)
                    and (requested is None or requested <= now - timedelta(minutes=15))):
                due_entries.append(entry)
            continue
        if entry.last_notified_item_id == target.matched_media_item_id:
            continue
        from internal.discovery.douban_wish import resolve_wish_trigger_users

        trigger_users = await resolve_wish_trigger_users(
            session,
            media_item_ids=[target.matched_media_item_id],
            watchlist_entry_ids=[entry.id],
        )
        if trigger_users:
            source_text = f"豆瓣想看（{'、'.join(trigger_users)}）"
            inc_title = f"已找到资源：{target.title}（来源：{source_text}）"
            inc_message = f"由 {source_text} 触发自动追更，已找到资源并入库，可以打开媒体详情检查或播放。"
            inc_context = {
                "watchlist_id": entry.id,
                "media_item_id": target.matched_media_item_id,
                "trigger_source": source_text,
                "trigger_users": trigger_users,
            }
        else:
            source_text = "手动追更清单"
            inc_title = f"已找到资源：{target.title}"
            inc_message = "由手动追更清单触发持续搜索，已找到资源并入库，可以打开媒体详情检查或播放。"
            inc_context = {
                "watchlist_id": entry.id,
                "media_item_id": target.matched_media_item_id,
                "trigger_source": source_text,
            }
        await record_incident(
            session, kind="watchlist_found", dedup_key=f"watchlist:{entry.id}",
            fingerprint=target.matched_media_item_id, severity="info",
            title=inc_title,
            message=inc_message,
            context=inc_context,
            action_path=f"/media?item={target.matched_media_item_id}",
        )
        entry.last_notified_item_id = target.matched_media_item_id
        count += 1
    if due_entries:
        from internal.monitoring import ensure_task_states

        await ensure_task_states(session)
        task = await session.get(TaskState, "catalog_supplement")
        assert task is not None
        if task.status != "running" and not task.run_requested:
            task.run_requested, task.cancel_requested = True, False
            for entry in due_entries:
                entry.last_requested_at = now
    await session.flush()
    return count
