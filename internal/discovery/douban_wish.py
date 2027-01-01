"""Synchronize personal Douban 'wish' entries with watchlist and Emby collections."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.logging import get_logger
from internal.config.settings import Settings
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    DoubanWishItem,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
    WatchlistEntry,
)
from internal.discovery.douban import (
    DoubanAuthError,
    DoubanClient,
    DoubanWishEntry,
    normalize_douban_user_id,
)
from internal.discovery.hot_targets import _resolve_douban_row
from internal.discovery.tmdb import TMDBClient, tmdb_media_type
from internal.emby.client import EmbyClient
from internal.emby.collection_order import (
    OrderedCollectionRule,
    publish_collection_order,
)
from internal.incidents import (
    record_incident,
    resolve_incident,
    send_ingest_summary_notification,
)
from internal.monitoring import request_task_run
from internal.watchlist import subscribe, unsubscribe

logger = get_logger(__name__)

_MATCH_BACKOFF_HOURS = (1, 6, 24, 168)
_EMBY_DIRTY_RETRY_INTERVAL = timedelta(minutes=3)
_AUTH_INCIDENT_KEY = "douban:auth_failed"


def _aware_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _match_backoff_delay(attempts: int) -> timedelta:
    index = min(max(attempts - 1, 0), len(_MATCH_BACKOFF_HOURS) - 1)
    return timedelta(hours=_MATCH_BACKOFF_HOURS[index])


@dataclass
class DoubanWishSyncResult:
    skipped: bool = False
    phase: str = ""
    channel: str = ""
    is_complete_snapshot: bool = False
    fetched: int = 0
    created: int = 0
    restored: int = 0
    removed: int = 0
    matched_new: int = 0
    match_failed: int = 0
    subscribed_new: int = 0
    unsubscribed: int = 0
    active_total: int = 0
    in_library: int = 0
    in_emby_collection: int = 0
    watching: int = 0
    unmatched: int = 0
    emby_added: int = 0
    emby_removed: int = 0
    emby_ok: bool = True
    emby_message: str = ""
    emby_user_name: str | None = None
    collection_name: str = "豆瓣想看"
    collections_view_visible: bool | None = None
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "is_complete_snapshot": self.is_complete_snapshot,
            "fetched": self.fetched,
            "created": self.created,
            "restored": self.restored,
            "removed": self.removed,
            "matched_new": self.matched_new,
            "match_failed": self.match_failed,
            "subscribed_new": self.subscribed_new,
            "unsubscribed": self.unsubscribed,
            "active_total": self.active_total,
            "in_library": self.in_library,
            "in_emby_collection": self.in_emby_collection,
            "watching": self.watching,
            "unmatched": self.unmatched,
            "emby_added": self.emby_added,
            "emby_removed": self.emby_removed,
            "emby_ok": self.emby_ok,
            "emby_message": self.emby_message,
            "emby_user_name": self.emby_user_name,
            "collection_name": self.collection_name,
            "collections_view_visible": self.collections_view_visible,
            "warnings": self.warnings[:10],
            "errors": self.errors[:10],
            "finished_at": datetime.now(timezone.utc).isoformat(),
        }


async def _load_playable_media_maps(
    session: AsyncSession,
) -> tuple[dict[str, MediaItem], dict[tuple[str, str], MediaItem]]:
    """Return playable MediaItem lookups by item.id and by (tmdb_kind, tmdb_id)."""
    rows = (
        await session.execute(
            select(MediaItem)
            .join(MediaFile, MediaFile.media_item_id == MediaItem.id)
            .join(MediaSource, MediaSource.media_file_id == MediaFile.id)
            .where(
                MediaItem.status == ItemStatus.active,
                MediaFile.status == ItemStatus.active,
                MediaSource.status == SourceStatus.available,
                MediaSource.share_file_id.is_not(None),
                MediaSource.share_file_id != "",
            )
            .order_by(MediaItem.created_at.asc())
            .distinct()
        )
    ).scalars().all()
    by_id: dict[str, MediaItem] = {}
    by_tmdb: dict[tuple[str, str], MediaItem] = {}
    for item in rows:
        by_id[item.id] = item
        if item.tmdb_id:
            try:
                kind = tmdb_media_type(item.media_type, item.extra_meta)
            except ValueError:
                continue
            by_tmdb.setdefault((kind, str(item.tmdb_id)), item)
    return by_id, by_tmdb


async def _resolve_wish_to_tmdb(
    tmdb: TMDBClient,
    douban: DoubanClient,
    wish: DoubanWishItem,
    *,
    cookie: str = "",
) -> tuple[dict | None, str | None, str | None]:
    """Resolve one DoubanWishItem to a TMDB row; returns (matched, resolved_douban_type, error)."""
    inferred_type = wish.douban_type if wish.douban_type in {"movie", "tv"} else "unknown"
    aliases: list[str] = []
    if wish.original_title and wish.original_title != wish.title:
        aliases.append(wish.original_title)
    year = wish.year

    if inferred_type == "unknown":
        info = await douban.subject_info(wish.douban_id, cookie=cookie)
        if info:
            if info.get("media_type") in {"movie", "tv"}:
                inferred_type = str(info["media_type"])
            if not year and info.get("year"):
                year = int(info["year"])
            for alias in info.get("aliases") or []:
                if alias and alias not in aliases and alias != wish.title:
                    aliases.append(alias)

    candidate_types = [inferred_type] if inferred_type in {"movie", "tv"} else ["movie", "tv"]

    async def _try_type(mtype: str) -> dict | None:
        base_row = {
            "douban_id": wish.douban_id,
            "media_type": mtype,
            "title": wish.title,
            "year": year,
        }
        matched = await _resolve_douban_row(
            tmdb,
            base_row,
            allow_earlier_year=(mtype == "tv"),
            enforce_availability=False,
        )
        if matched:
            return matched

        extra_aliases = list(aliases)
        if not extra_aliases:
            try:
                for alias in await douban.aliases(wish.douban_id, media_type=mtype):
                    if alias and alias not in extra_aliases and alias != wish.title:
                        extra_aliases.append(alias)
            except (httpx.HTTPError, ValueError, KeyError):
                pass
        for alias in extra_aliases:
            alt = await _resolve_douban_row(
                tmdb,
                {**base_row, "title": alias},
                allow_earlier_year=(mtype == "tv"),
                enforce_availability=False,
            )
            if alt:
                return alt
        return None

    try:
        for mtype in candidate_types:
            matched = await _try_type(mtype)
            if matched:
                return matched, mtype, None
    except httpx.HTTPError as exc:
        return None, inferred_type if inferred_type != "unknown" else None, f"TMDB 查询失败：{type(exc).__name__}"

    return None, inferred_type if inferred_type != "unknown" else None, "未能自动匹配到对应的 TMDB 条目，可在后台手动绑定"


async def _preferred_media_type(
    session: AsyncSession,
    *,
    tmdb_kind: str,
    tmdb_id: str,
    playable_by_tmdb: dict[tuple[str, str], MediaItem],
) -> MediaType:
    existing_item = playable_by_tmdb.get((tmdb_kind, tmdb_id))
    if existing_item is not None:
        return existing_item.media_type
    candidate_types = (
        [MediaType.movie, MediaType.documentary, MediaType.anime]
        if tmdb_kind == "movie"
        else [MediaType.anime, MediaType.tv, MediaType.documentary]
    )
    existing_target = (
        await session.execute(
            select(CatalogTarget)
            .where(
                CatalogTarget.tmdb_id == tmdb_id,
                CatalogTarget.media_type.in_(candidate_types),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing_target is not None:
        return existing_target.media_type
    return MediaType.movie if tmdb_kind == "movie" else MediaType.tv


def _refresh_local_media_links(
    items: list[DoubanWishItem],
    playable_by_id: dict[str, MediaItem],
    playable_by_tmdb: dict[tuple[str, str], MediaItem],
) -> int:
    """Attach/verify local playable MediaItem references; return count newly linked."""
    newly_linked = 0
    for wish in items:
        previous = wish.media_item_id
        if wish.media_item_id and wish.media_item_id not in playable_by_id:
            wish.media_item_id = None
        if wish.media_item_id is None and wish.tmdb_id and wish.media_type is not None:
            try:
                kind = tmdb_media_type(wish.media_type)
            except ValueError:
                kind = "movie" if wish.media_type == MediaType.movie else "tv"
            found = playable_by_tmdb.get((kind, str(wish.tmdb_id)))
            if found is not None:
                wish.media_item_id = found.id
                wish.media_type = found.media_type
                if previous != found.id:
                    newly_linked += 1
    return newly_linked


def _wish_state_label(wish: DoubanWishItem) -> str:
    if wish.status == "removed":
        return "removed"
    if wish.match_status != "matched" or not wish.tmdb_id:
        return "unmatched"
    if wish.media_item_id:
        return "synced" if wish.in_emby_collection else "pending_emby"
    return "watching"


def serialize_wish_item(
    wish: DoubanWishItem,
    *,
    media_item: MediaItem | None = None,
    watchlist_entry: WatchlistEntry | None = None,
    target: CatalogTarget | None = None,
) -> dict[str, Any]:
    state = _wish_state_label(wish)
    payload: dict[str, Any] = {
        "id": wish.id,
        "douban_user_id": wish.douban_user_id,
        "douban_id": wish.douban_id,
        "title": wish.title,
        "original_title": wish.original_title,
        "year": wish.year,
        "douban_type": wish.douban_type,
        "douban_url": wish.douban_url or f"https://movie.douban.com/subject/{wish.douban_id}/",
        "poster_url": wish.poster_url,
        "wish_at": _aware_utc(wish.wish_at),
        "status": wish.status,
        "state": state,
        "tmdb_id": wish.tmdb_id,
        "media_type": wish.media_type.value if wish.media_type else None,
        "match_status": wish.match_status,
        "match_error": wish.match_error,
        "media_item_id": wish.media_item_id,
        "media_title": media_item.title if media_item else None,
        "media_poster_path": media_item.poster_path if media_item else None,
        "watchlist_entry_id": wish.watchlist_entry_id if watchlist_entry else None,
        "managed_watchlist": bool(wish.managed_watchlist and watchlist_entry),
        "watchlist_paused": bool(watchlist_entry.paused) if watchlist_entry else False,
        "search_attempts": int(target.search_attempts) if target else 0,
        "in_emby_collection": bool(wish.in_emby_collection),
        "emby_item_id": wish.emby_item_id,
        "emby_synced_at": _aware_utc(wish.emby_synced_at),
        "last_seen_at": _aware_utc(wish.last_seen_at),
        "removed_at": _aware_utc(wish.removed_at),
    }
    return payload


async def reconcile_douban_wish_emby_collection(
    session: AsyncSession,
    settings: Settings,
    *,
    emby: EmbyClient | None = None,
    redis: Any = None,
    only_if_dirty: bool = False,
    notify_new_ready: bool = False,
) -> dict[str, Any]:
    """Reconcile locally available Douban wish items with the target Emby BoxSet collection."""
    raw_uid = str(settings.douban_user_id or "").strip()
    if not raw_uid:
        return {"ok": True, "skipped": True, "message": "未配置豆瓣用户 ID"}
    try:
        uid = normalize_douban_user_id(raw_uid)
    except ValueError as exc:
        return {"ok": False, "skipped": True, "message": str(exc)}

    collection_name = str(settings.douban_wish_collection_name or "").strip() or "豆瓣想看"
    emby_client = emby or EmbyClient(settings)
    if not emby_client.enabled:
        return {
            "ok": False,
            "skipped": True,
            "collection_name": collection_name,
            "message": "未配置 Emby，跳过合集同步",
        }

    items = list(
        (
            await session.execute(
                select(DoubanWishItem)
                .where(DoubanWishItem.douban_user_id == uid)
                .order_by(DoubanWishItem.wish_at.desc().nullslast(), DoubanWishItem.created_at.desc())
            )
        ).scalars().all()
    )
    if not items:
        return {
            "ok": True,
            "skipped": True,
            "collection_name": collection_name,
            "added": 0,
            "removed": 0,
            "in_emby_collection": 0,
            "message": "暂无豆瓣想看记录",
        }

    playable_by_id, playable_by_tmdb = await _load_playable_media_maps(session)
    _refresh_local_media_links(items, playable_by_id, playable_by_tmdb)

    now = datetime.now(timezone.utc)
    if only_if_dirty:
        has_dirty = False
        for wish in items:
            if wish.status == "active" and wish.media_item_id and not wish.in_emby_collection:
                last_try = _aware_utc(wish.emby_synced_at)
                if last_try is None or now - last_try >= _EMBY_DIRTY_RETRY_INTERVAL:
                    has_dirty = True
                    break
            if wish.status == "removed" and wish.in_emby_collection and settings.douban_wish_sync_removals:
                has_dirty = True
                break
        if not has_dirty:
            return {
                "ok": True,
                "skipped": True,
                "collection_name": collection_name,
                "added": 0,
                "removed": 0,
                "in_emby_collection": sum(1 for w in items if w.status == "active" and w.in_emby_collection),
                "message": "Emby 合集已是最新状态",
            }

    target_user = await emby_client.resolve_target_user(settings.douban_wish_emby_user_id)
    if (
        settings.douban_wish_emby_user_id
        and settings.douban_wish_emby_user_id != "__all__"
        and target_user is None
    ):
        return {
            "ok": False,
            "collection_name": collection_name,
            "message": f"指定的 Emby 用户不存在：{settings.douban_wish_emby_user_id}",
        }
    user_id = target_user["id"] if target_user else None

    try:
        index = await emby_client.build_primary_item_index(user_id=user_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to build Emby primary item index: %s", exc)
        return {
            "ok": False,
            "collection_name": collection_name,
            "message": f"读取 Emby 媒体库条目失败：{exc}",
        }

    by_sw = index["by_streamweave"]
    by_tmdb = index["by_tmdb"]

    def _lookup_emby_id(wish: DoubanWishItem) -> str | None:
        if wish.media_item_id and wish.media_item_id in by_sw:
            return by_sw[wish.media_item_id]
        if wish.tmdb_id and wish.media_type is not None:
            media_obj = playable_by_id.get(wish.media_item_id or "")
            try:
                kind = tmdb_media_type(
                    media_obj.media_type if media_obj else wish.media_type,
                    media_obj.extra_meta if media_obj else None,
                )
            except ValueError:
                kind = "movie" if wish.media_type == MediaType.movie else "tv"
            if (kind, str(wish.tmdb_id)) in by_tmdb:
                return by_tmdb[(kind, str(wish.tmdb_id))]
        return None

    desired_emby_ids: list[str] = []
    desired_wishes_by_emby_id: dict[str, list[DoubanWishItem]] = {}
    remove_candidate_ids: set[str] = set()
    previously_not_in_collection: set[str] = set()

    for wish in items:
        if wish.status == "active" and wish.media_item_id:
            if not wish.in_emby_collection:
                previously_not_in_collection.add(wish.id)
            emby_id = _lookup_emby_id(wish)
            if emby_id:
                wish.emby_item_id = emby_id
                desired_emby_ids.append(emby_id)
                desired_wishes_by_emby_id.setdefault(emby_id, []).append(wish)
            else:
                # Record attempt timestamp so dirty-poll backs off until Emby finishes scanning.
                wish.emby_synced_at = now
        elif wish.status == "removed":
            if settings.douban_wish_sync_removals and (wish.in_emby_collection or wish.emby_item_id):
                emby_id = wish.emby_item_id or _lookup_emby_id(wish)
                if emby_id:
                    remove_candidate_ids.add(emby_id)
        elif wish.status == "active" and not wish.media_item_id and wish.in_emby_collection:
            wish.in_emby_collection = False

    sync_res = await emby_client.sync_collection_items(
        collection_name=collection_name,
        desired_item_ids=desired_emby_ids,
        remove_candidate_ids=remove_candidate_ids if settings.douban_wish_sync_removals else set(),
        preferred_user_id=settings.douban_wish_emby_user_id,
    )
    if not sync_res.get("ok"):
        await session.flush()
        return sync_res

    active_emby_set = set(sync_res.get("active_item_ids") or [])
    newly_added_wishes: list[DoubanWishItem] = []

    for wish in items:
        if wish.status == "active" and wish.media_item_id and wish.emby_item_id in active_emby_set:
            if wish.id in previously_not_in_collection:
                newly_added_wishes.append(wish)
            wish.in_emby_collection = True
            wish.emby_synced_at = now
        elif wish.status == "removed" and settings.douban_wish_sync_removals:
            if wish.in_emby_collection:
                wish.in_emby_collection = False
                wish.emby_synced_at = now

    await session.flush()

    collection_id = str(sync_res.get("collection_id") or "").strip()
    if collection_id:
        ranks_by_emby_id: dict[str, int] = {}
        ranks_by_tmdb: dict[str, int] = {}
        rank_pos = 0
        for wish in items:
            if (
                wish.status != "active"
                or not wish.media_item_id
                or not wish.emby_item_id
                or wish.emby_item_id not in active_emby_set
            ):
                continue
            emby_item_id = str(wish.emby_item_id).strip()
            if not emby_item_id or emby_item_id in ranks_by_emby_id:
                continue
            rank_pos += 1
            ranks_by_emby_id[emby_item_id] = rank_pos
            if wish.tmdb_id and wish.media_type is not None:
                media_obj = playable_by_id.get(wish.media_item_id or "")
                try:
                    kind = tmdb_media_type(
                        media_obj.media_type if media_obj else wish.media_type,
                        media_obj.extra_meta if media_obj else None,
                    )
                except ValueError:
                    kind = "movie" if wish.media_type == MediaType.movie else "tv"
                ranks_by_tmdb.setdefault(f"{kind}:{wish.tmdb_id}", rank_pos)

        try:
            await publish_collection_order(
                OrderedCollectionRule(
                    collection_id=collection_id,
                    collection_name=collection_name,
                    kind="douban_wish",
                    title_prefix_template="",
                    ranks=ranks_by_emby_id,
                    tmdb_ranks=ranks_by_tmdb,
                    updated_at=int(time.time()),
                ),
                redis=redis,
            )
        except Exception:  # noqa: BLE001
            logger.debug("Best-effort Douban wish collection order publish skipped", exc_info=True)

        changed = bool(
            sync_res.get("created")
            or int(sync_res.get("added") or 0) > 0
            or int(sync_res.get("removed") or 0) > 0
        )
        try:
            await emby_client.refresh_native_collection_poster(
                collection_id=collection_id,
                force_refresh=changed,
            )
        except Exception:  # noqa: BLE001
            logger.debug("Best-effort Emby native poster refresh skipped", exc_info=True)

        try:
            await emby_client.refresh_collections_view_poster(
                force_refresh=bool(sync_res.get("created")),
            )
        except Exception:  # noqa: BLE001
            logger.debug("Best-effort Emby collections view poster refresh skipped", exc_info=True)

        try:
            await emby_client.ensure_collections_view_first()
        except Exception:  # noqa: BLE001
            logger.debug("Best-effort Emby collections ordering skipped", exc_info=True)

    if notify_new_ready and newly_added_wishes:
        try:
            titles = [w.title for w in newly_added_wishes[:10]]
            first = newly_added_wishes[0]
            first_item = playable_by_id.get(first.media_item_id or "")
            await send_ingest_summary_notification(
                session,
                titles=titles,
                total_new=len(newly_added_wishes),
                source_label=f"豆瓣想看 · 已同步至合集「{collection_name}」",
                poster_item_id=first.media_item_id,
                poster_path=first_item.poster_path if first_item else None,
            )
        except Exception:  # noqa: BLE001
            logger.debug("Best-effort Douban wish ready notification skipped", exc_info=True)

    return {
        **sync_res,
        "in_emby_collection": sum(1 for w in items if w.status == "active" and w.in_emby_collection),
    }


async def sync_douban_wish(
    session: AsyncSession,
    settings: Settings,
    *,
    tmdb: TMDBClient | None = None,
    douban: DoubanClient | None = None,
    emby: EmbyClient | None = None,
    progress_callback: Callable[[str, int, int], Awaitable[None]] | None = None,
) -> DoubanWishSyncResult:
    """Run full personal Douban wish list synchronization."""
    collection_name = str(settings.douban_wish_collection_name or "").strip() or "豆瓣想看"
    result = DoubanWishSyncResult(collection_name=collection_name)

    raw_uid = str(settings.douban_user_id or "").strip()
    if not raw_uid:
        result.skipped = True
        result.phase = "未配置豆瓣用户 ID，已跳过同步"
        return result
    try:
        uid = normalize_douban_user_id(raw_uid)
    except ValueError as exc:
        result.errors.append(str(exc))
        result.phase = str(exc)
        return result

    tmdb_client = tmdb or TMDBClient(settings)
    if not tmdb_client.configured:
        result.skipped = True
        result.phase = "未配置 TMDB 凭据，无法匹配豆瓣想看影片"
        return result

    douban_client = douban or DoubanClient(settings)
    emby_client = emby or EmbyClient(settings)

    async def report(phase: str, completed: int, total: int) -> None:
        if progress_callback is not None:
            await progress_callback(phase, completed, total)

    await report("正在抓取豆瓣账号「想看」清单", 0, 0)
    try:
        fetched_result = await douban_client.user_wish_list(
            uid,
            cookie=settings.douban_cookie,
            limit=settings.douban_wish_max_items,
        )
    except DoubanAuthError as exc:
        msg = str(exc)
        await record_incident(
            session,
            kind="douban_auth_failed",
            dedup_key=_AUTH_INCIDENT_KEY,
            fingerprint=msg[:120],
            severity="warning",
            title="豆瓣想看抓取受限或 Cookie 已失效",
            message=f"{msg}。请前往「系统设置 → 豆瓣想看」更新豆瓣 Cookie 或确认主页公开权限。",
            context={"douban_user_id": uid},
            action_path="/settings?section=douban_wish",
        )
        await session.flush()
        result.errors.append(msg)
        result.phase = "豆瓣想看认证失效或触发风控"
        return result

    existing_rows = list(
        (
            await session.execute(
                select(DoubanWishItem).where(DoubanWishItem.douban_user_id == uid)
            )
        ).scalars().all()
    )
    existing_by_douban_id = {row.douban_id: row for row in existing_rows}
    existing_active_count = sum(1 for row in existing_rows if row.status == "active")

    # Safety guard: if we already tracked a sizable active wish list and suddenly
    # receive zero entries from a non-RSS fetch, treat as likely silent block/cookie expiry.
    if (
        len(fetched_result.items) == 0
        and fetched_result.total in {None, 0}
        and existing_active_count >= 5
        and not fetched_result.is_complete_snapshot
    ):
        msg = "豆瓣返回空想看列表且未确认完整快照，已保护现有合集不被清空"
        result.warnings.append(msg)
        result.phase = msg
        return result

    await resolve_incident(session, _AUTH_INCIDENT_KEY, reset_fingerprint=True)

    result.channel = fetched_result.channel
    result.is_complete_snapshot = fetched_result.is_complete_snapshot
    result.fetched = len(fetched_result.items)
    result.warnings.extend(fetched_result.warnings)

    now = datetime.now(timezone.utc)
    seen_douban_ids: set[str] = set()
    for entry in fetched_result.items:
        seen_douban_ids.add(entry.douban_id)
        row = existing_by_douban_id.get(entry.douban_id)
        if row is None:
            row = DoubanWishItem(
                douban_user_id=uid,
                douban_id=entry.douban_id,
                title=entry.title,
                original_title=entry.original_title,
                year=entry.year,
                douban_type=entry.douban_type,
                douban_url=entry.douban_url,
                poster_url=entry.poster_url,
                wish_at=entry.wish_at,
                status="active",
                last_seen_at=now,
            )
            session.add(row)
            existing_by_douban_id[entry.douban_id] = row
            existing_rows.append(row)
            result.created += 1
        else:
            row.title = entry.title or row.title
            if entry.original_title:
                row.original_title = entry.original_title
            if entry.year:
                row.year = entry.year
            if entry.douban_type in {"movie", "tv"} and row.douban_type == "unknown":
                row.douban_type = entry.douban_type
            if entry.douban_url:
                row.douban_url = entry.douban_url
            if entry.poster_url:
                row.poster_url = entry.poster_url
            if entry.wish_at:
                row.wish_at = entry.wish_at
            row.last_seen_at = now
            if row.status == "removed":
                row.status = "active"
                row.removed_at = None
                result.restored += 1

    if fetched_result.is_complete_snapshot:
        for row in existing_rows:
            if row.status == "active" and row.douban_id not in seen_douban_ids:
                row.status = "removed"
                row.removed_at = now
                result.removed += 1

    await session.flush()

    playable_by_id, playable_by_tmdb = await _load_playable_media_maps(session)

    # Resolve TMDB identities for active entries lacking a cached match and due for retry.
    to_match = [
        row
        for row in existing_rows
        if row.status == "active"
        and (row.match_status != "matched" or not row.tmdb_id)
        and (
            _aware_utc(row.next_match_at) is None
            or (_aware_utc(row.next_match_at) or now) <= now
        )
    ]

    if to_match:
        await report(f"正在匹配 TMDB 影片身份（待匹配 {len(to_match)} 部）", 0, len(to_match))
        semaphore = asyncio.Semaphore(6)

        async def _match_one(row: DoubanWishItem) -> tuple[DoubanWishItem, dict | None, str | None, str | None]:
            async with semaphore:
                matched, inferred_type, err = await _resolve_wish_to_tmdb(
                    tmdb_client,
                    douban_client,
                    row,
                    cookie=settings.douban_cookie,
                )
                return row, matched, inferred_type, err

        outcomes = await asyncio.gather(*(_match_one(row) for row in to_match))
        for idx, (row, matched, inferred_type, err) in enumerate(outcomes, start=1):
            if inferred_type in {"movie", "tv"} and row.douban_type == "unknown":
                row.douban_type = inferred_type
            if matched:
                tmdb_kind = str(matched["media_type"])
                tmdb_id = str(matched["tmdb_id"])
                row.tmdb_id = tmdb_id
                row.media_type = await _preferred_media_type(
                    session,
                    tmdb_kind=tmdb_kind,
                    tmdb_id=tmdb_id,
                    playable_by_tmdb=playable_by_tmdb,
                )
                row.match_status = "matched"
                row.match_error = None
                row.next_match_at = None
                if matched.get("year") and not row.year:
                    row.year = int(matched["year"])
                result.matched_new += 1
            else:
                row.match_attempts = int(row.match_attempts or 0) + 1
                row.match_status = "unmatched"
                row.match_error = err or "未找到匹配的 TMDB 条目"
                row.next_match_at = now + _match_backoff_delay(row.match_attempts)
                result.match_failed += 1
            if idx % 10 == 0 or idx == len(outcomes):
                await report(f"正在匹配 TMDB 影片身份 {idx}/{len(outcomes)}", idx, len(outcomes))

    # Refresh local playable MediaItem links for all rows.
    _refresh_local_media_links(existing_rows, playable_by_id, playable_by_tmdb)

    # Link missing active entries to Watchlist if auto_subscribe is enabled.
    await report("正在联动追更清单与媒体库", len(to_match), max(len(to_match), 1))
    if settings.douban_wish_auto_subscribe:
        for row in existing_rows:
            if (
                row.status != "active"
                or row.match_status != "matched"
                or not row.tmdb_id
                or row.media_type is None
                or row.media_item_id is not None
            ):
                continue
            target = (
                await session.execute(
                    select(CatalogTarget).where(
                        CatalogTarget.tmdb_id == row.tmdb_id,
                        CatalogTarget.media_type == row.media_type,
                    )
                )
            ).scalar_one_or_none()
            existing_watch: WatchlistEntry | None = None
            if target is not None:
                existing_watch = (
                    await session.execute(
                        select(WatchlistEntry).where(WatchlistEntry.target_id == target.id)
                    )
                ).scalar_one_or_none()
            if existing_watch is not None:
                row.watchlist_entry_id = existing_watch.id
                continue

            details: dict[str, Any] = {"title": row.title, "name": row.title}
            if row.year:
                details["release_date"] = f"{row.year}-01-01"
                details["first_air_date"] = f"{row.year}-01-01"
            if target is None:
                try:
                    fetched_details = await tmdb_client.details(
                        tmdb_media_type(row.media_type), row.tmdb_id
                    )
                    if isinstance(fetched_details, dict) and fetched_details:
                        details = fetched_details
                except httpx.HTTPError as exc:
                    result.warnings.append(f"《{row.title}》获取 TMDB 详情失败，已按基础片名加入追更（{type(exc).__name__}）")
            try:
                entry, _ = await subscribe(
                    session,
                    tmdb_id=row.tmdb_id,
                    media_type=row.media_type,
                    details=details,
                )
                row.watchlist_entry_id = entry.id
                row.managed_watchlist = True
                result.subscribed_new += 1
            except ValueError as exc:
                result.errors.append(f"《{row.title}》加入追更失败：{exc}")

        if result.subscribed_new > 0:
            await request_task_run(session, "catalog_supplement")

    # Clean up managed, still-unmatched watchlist entries for removed wish items.
    if settings.douban_wish_sync_removals:
        for row in existing_rows:
            if row.status != "removed" or not row.managed_watchlist or not row.watchlist_entry_id:
                continue
            entry = await session.get(WatchlistEntry, row.watchlist_entry_id)
            if entry is not None:
                target = await session.get(CatalogTarget, entry.target_id)
                if target is not None and target.status != CatalogTargetStatus.matched:
                    await unsubscribe(session, entry, target)
                    result.unsubscribed += 1
            row.managed_watchlist = False
            row.watchlist_entry_id = None

    await session.flush()

    # Sync Emby collection.
    await report("正在同步 Emby「想看」合集", len(to_match), max(len(to_match), 1))
    emby_sync = await reconcile_douban_wish_emby_collection(
        session,
        settings,
        emby=emby_client,
        only_if_dirty=False,
        notify_new_ready=False,
    )
    result.emby_ok = bool(emby_sync.get("ok"))
    result.emby_message = str(emby_sync.get("message") or "")
    result.emby_added = int(emby_sync.get("added") or 0)
    result.emby_removed = int(emby_sync.get("removed") or 0)
    result.emby_user_name = emby_sync.get("user_name")
    result.collections_view_visible = emby_sync.get("collections_view_visible")
    if not result.emby_ok and not emby_sync.get("skipped"):
        result.errors.append(result.emby_message or "Emby 合集同步失败")

    active_rows = [row for row in existing_rows if row.status == "active"]
    result.active_total = len(active_rows)
    result.in_library = sum(1 for row in active_rows if row.media_item_id)
    result.in_emby_collection = sum(1 for row in active_rows if row.in_emby_collection)
    result.unmatched = sum(1 for row in active_rows if row.match_status != "matched" or not row.tmdb_id)
    result.watching = sum(
        1
        for row in active_rows
        if row.match_status == "matched" and row.tmdb_id and not row.media_item_id
    )
    result.phase = (
        f"同步完成：想看 {result.active_total} 部，"
        f"已入合集 {result.in_emby_collection} 部，"
        f"追更中 {result.watching} 部"
        + (f"，待匹配 {result.unmatched} 部" if result.unmatched else "")
    )
    await session.flush()
    return result


async def bind_douban_wish_tmdb(
    session: AsyncSession,
    settings: Settings,
    wish: DoubanWishItem,
    *,
    tmdb_id: str,
    media_type: MediaType,
    details: dict[str, Any],
    emby: EmbyClient | None = None,
) -> dict[str, Any]:
    """Manually bind a DoubanWishItem to an explicit TMDB identity and sync downstream."""
    wish.tmdb_id = str(tmdb_id)
    wish.media_type = media_type
    wish.match_status = "matched"
    wish.match_error = None
    wish.next_match_at = None
    wish.media_item_id = None
    if wish.douban_type == "unknown":
        wish.douban_type = "movie" if media_type == MediaType.movie else "tv"

    playable_by_id, playable_by_tmdb = await _load_playable_media_maps(session)
    _refresh_local_media_links([wish], playable_by_id, playable_by_tmdb)

    if wish.status == "active" and wish.media_item_id is None and settings.douban_wish_auto_subscribe:
        target = (
            await session.execute(
                select(CatalogTarget).where(
                    CatalogTarget.tmdb_id == wish.tmdb_id,
                    CatalogTarget.media_type == wish.media_type,
                )
            )
        ).scalar_one_or_none()
        existing_watch = None
        if target is not None:
            existing_watch = (
                await session.execute(
                    select(WatchlistEntry).where(WatchlistEntry.target_id == target.id)
                )
            ).scalar_one_or_none()
        if existing_watch is not None:
            wish.watchlist_entry_id = existing_watch.id
        else:
            entry, _ = await subscribe(
                session,
                tmdb_id=wish.tmdb_id,
                media_type=wish.media_type,
                details=details,
            )
            wish.watchlist_entry_id = entry.id
            wish.managed_watchlist = True
            await request_task_run(session, "catalog_supplement")

    await session.flush()
    emby_result = None
    if wish.status == "active" and wish.media_item_id:
        emby_result = await reconcile_douban_wish_emby_collection(
            session,
            settings,
            emby=emby,
            only_if_dirty=False,
            notify_new_ready=False,
        )
    return {"wish": wish, "emby": emby_result}
