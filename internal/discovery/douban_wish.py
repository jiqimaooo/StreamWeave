"""Synchronize per-Emby-user Douban 'wish' entries with watchlist and Emby collections."""

from __future__ import annotations

import asyncio
import inspect
import json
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
    DoubanWishBinding,
    DoubanWishItem,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
    SystemSetting,
    WatchlistEntry,
)
from internal.discovery.douban import (
    DoubanAuthError,
    DoubanClient,
    normalize_douban_user_id,
)
from internal.discovery.douban_poster import (
    compute_wish_default_poster_fingerprint,
    get_poster_fingerprint,
    is_wish_default_poster_fingerprint,
    render_douban_wish_default_poster,
    set_poster_fingerprint,
)
from internal.discovery.hot_targets import _resolve_douban_row
from internal.discovery.tmdb import TMDBClient, tmdb_media_type
from internal.emby.client import (
    EmbyClient,
    WISH_OWNER_TAG_PREFIX,
    normalize_emby_user_id,
    wish_owner_tag,
)
from internal.emby.collection_order import (
    OrderedCollectionRule,
    WishCollectionOwner,
    publish_collection_order,
    publish_wish_owners,
)
from internal.incidents import (
    record_incident,
    resolve_incident,
    send_ingest_summary_notification,
)
from internal.monitoring import request_task_run
from internal.security.auth import decrypt_secret, encrypt_secret
from internal.watchlist import subscribe, unsubscribe

logger = get_logger(__name__)

_MATCH_BACKOFF_HOURS = (1, 6, 24, 168)
_EMBY_DIRTY_RETRY_INTERVAL = timedelta(minutes=3)
_AUTH_INCIDENT_KEY = "douban:auth_failed"
WISH_ORDER_KIND_PREFIX = "douban_wish:"


def _aware_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _match_backoff_delay(attempts: int) -> timedelta:
    index = min(max(attempts - 1, 0), len(_MATCH_BACKOFF_HOURS) - 1)
    return timedelta(hours=_MATCH_BACKOFF_HOURS[index])


def wish_display_name(settings: Settings) -> str:
    return str(settings.douban_wish_collection_name or "").strip() or "豆瓣想看"


def internal_wish_collection_name(display_name: str, emby_user_name: str | None) -> str:
    base = str(display_name or "").strip() or "豆瓣想看"
    uname = str(emby_user_name or "").strip()
    if not uname:
        return base
    return f"{base} · {uname}"


def wish_order_kind(emby_user_id: str | None) -> str:
    uid = normalize_emby_user_id(emby_user_id)
    if not uid:
        return "douban_wish"
    return f"{WISH_ORDER_KIND_PREFIX}{uid}"


def auth_incident_key(emby_user_id: str | None) -> str:
    uid = normalize_emby_user_id(emby_user_id)
    if not uid:
        return _AUTH_INCIDENT_KEY
    return f"{_AUTH_INCIDENT_KEY}:{uid}"


def decrypt_binding_cookie(binding: DoubanWishBinding | None) -> str:
    if binding is None or not binding.douban_cookie_encrypted:
        return ""
    try:
        return decrypt_secret(binding.douban_cookie_encrypted)
    except Exception:  # noqa: BLE001
        logger.warning(
            "Failed to decrypt douban cookie for emby_user_id=%s",
            binding.emby_user_id,
        )
        return ""


def encrypt_binding_cookie(cookie: str | None) -> str | None:
    cleaned = str(cookie or "").strip()
    if not cleaned:
        return None
    return encrypt_secret(cleaned)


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
    per_user: list[dict[str, Any]] = field(default_factory=list)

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
            "per_user": self.per_user,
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
        "emby_user_id": wish.emby_user_id,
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


async def _can_unsubscribe_wish_entry(
    session: AsyncSession,
    watchlist_entry_id: str,
    *,
    excluding_wish_id: str,
) -> bool:
    """Only allow unsubscribing when no other active user wish item references this watchlist entry."""
    other = (
        await session.execute(
            select(DoubanWishItem.id)
            .where(
                DoubanWishItem.watchlist_entry_id == watchlist_entry_id,
                DoubanWishItem.status == "active",
                DoubanWishItem.id != excluding_wish_id,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return other is None


async def resolve_wish_trigger_users(
    session: AsyncSession,
    *,
    media_item_ids: list[str] | set[str] | None = None,
    watchlist_entry_ids: list[str] | set[str] | None = None,
) -> list[str]:
    """Return deduplicated Emby user names whose active Douban Wish triggered the given media/watchlist."""
    m_ids = [str(i).strip() for i in (media_item_ids or []) if str(i or "").strip()]
    w_ids = [str(i).strip() for i in (watchlist_entry_ids or []) if str(i or "").strip()]
    if not m_ids and not w_ids:
        return []

    conditions = []
    if m_ids:
        conditions.append(DoubanWishItem.media_item_id.in_(m_ids))
    if w_ids:
        conditions.append(DoubanWishItem.watchlist_entry_id.in_(w_ids))

    from sqlalchemy import or_

    wishes = list(
        (
            await session.execute(
                select(DoubanWishItem).where(
                    DoubanWishItem.status == "active",
                    or_(*conditions),
                )
            )
        ).scalars().all()
    )

    # Fallback: match newly ingested MediaItems by (tmdb_id, media_type) before media_item_id is linked.
    if m_ids:
        media_rows = (
            await session.execute(
                select(MediaItem.tmdb_id, MediaItem.media_type).where(
                    MediaItem.id.in_(m_ids),
                    MediaItem.tmdb_id.is_not(None),
                )
            )
        ).all()
        tmdb_ids = {str(r[0]).strip() for r in media_rows if r[0]}
        if tmdb_ids:
            extra_wishes = list(
                (
                    await session.execute(
                        select(DoubanWishItem).where(
                            DoubanWishItem.status == "active",
                            DoubanWishItem.tmdb_id.in_(tmdb_ids),
                        )
                    )
                ).scalars().all()
            )
            seen_ids = {w.id for w in wishes}
            for w in extra_wishes:
                if w.id not in seen_ids:
                    wishes.append(w)
                    seen_ids.add(w.id)

    if not wishes:
        return []

    emby_uids = {w.emby_user_id for w in wishes if w.emby_user_id}
    name_by_uid: dict[str, str] = {}
    if emby_uids:
        bindings = (
            await session.execute(
                select(DoubanWishBinding).where(DoubanWishBinding.emby_user_id.in_(emby_uids))
            )
        ).scalars().all()
        for b in bindings:
            name_by_uid[b.emby_user_id] = b.emby_user_name or b.emby_user_id

    labels: list[str] = []
    seen_labels: set[str] = set()
    for w in wishes:
        label = (
            name_by_uid.get(w.emby_user_id)
            or (w.emby_user_id if w.emby_user_id else None)
            or (f"豆瓣:{w.douban_user_id}" if w.douban_user_id else None)
        )
        if label and label not in seen_labels:
            seen_labels.add(label)
            labels.append(label)
    return labels


async def ensure_emby_user_bindings(
    session: AsyncSession,
    settings: Settings,
    *,
    emby: EmbyClient | None = None,
    refresh_users: bool = True,
) -> list[DoubanWishBinding]:
    """Ensure every active Emby user has a DoubanWishBinding and migrate legacy global settings once."""
    existing = list(
        (
            await session.execute(
                select(DoubanWishBinding).order_by(DoubanWishBinding.created_at.asc())
            )
        ).scalars().all()
    )
    by_uid: dict[str, DoubanWishBinding] = {b.emby_user_id: b for b in existing}
    admin_uids: set[str] = set()

    emby_client = emby or EmbyClient(settings)
    users_fetched: list[dict[str, Any]] = []
    if refresh_users and emby_client.enabled:
        try:
            users_fetched = await emby_client.list_users()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Emby user discovery skipped: %s", exc)

    for user in users_fetched:
        if user.get("disabled"):
            continue
        uid = str(user.get("id") or "").strip()
        if not uid:
            continue
        uname = str(user.get("name") or uid).strip() or uid
        if user.get("is_admin"):
            admin_uids.add(uid)
        row = by_uid.get(uid)
        if row is None:
            row = DoubanWishBinding(
                emby_user_id=uid,
                emby_user_name=uname,
                auto_subscribe=True,
                sync_removals=True,
                max_items=int(settings.douban_wish_max_items or 500),
            )
            session.add(row)
            by_uid[uid] = row
        elif row.emby_user_name != uname:
            row.emby_user_name = uname

    # One-time seamless migration of legacy single-user global settings -> target Emby user binding.
    raw_legacy_uid = str(settings.douban_user_id or "").strip()
    has_any_bound = any(bool(b.douban_user_id) for b in by_uid.values())
    if raw_legacy_uid and not has_any_bound and by_uid:
        try:
            legacy_uid = normalize_douban_user_id(raw_legacy_uid)
        except ValueError:
            legacy_uid = ""
        if legacy_uid:
            preferred = str(settings.douban_wish_emby_user_id or "").strip()
            target_binding: DoubanWishBinding | None = None
            if preferred and preferred != "__all__" and preferred in by_uid:
                target_binding = by_uid[preferred]
            if target_binding is None:
                for uid in by_uid:
                    if uid in admin_uids:
                        target_binding = by_uid[uid]
                        break
            if target_binding is None:
                target_binding = next(iter(by_uid.values()))

            target_binding.douban_user_id = legacy_uid
            if settings.douban_cookie:
                target_binding.douban_cookie_encrypted = encrypt_binding_cookie(settings.douban_cookie)
            target_binding.auto_subscribe = bool(settings.douban_wish_auto_subscribe)
            target_binding.sync_removals = bool(settings.douban_wish_sync_removals)
            target_binding.max_items = int(settings.douban_wish_max_items or 500)

            # Claim legacy DoubanWishItem rows whose emby_user_id was empty.
            legacy_items = list(
                (
                    await session.execute(
                        select(DoubanWishItem).where(
                            DoubanWishItem.emby_user_id == "",
                            DoubanWishItem.douban_user_id == legacy_uid,
                        )
                    )
                ).scalars().all()
            )
            if legacy_items:
                existing_owned_ids = set(
                    (
                        await session.execute(
                            select(DoubanWishItem.douban_id).where(
                                DoubanWishItem.emby_user_id == target_binding.emby_user_id,
                                DoubanWishItem.douban_user_id == legacy_uid,
                            )
                        )
                    ).scalars().all()
                )
                for item in legacy_items:
                    if item.douban_id not in existing_owned_ids:
                        item.emby_user_id = target_binding.emby_user_id
                        existing_owned_ids.add(item.douban_id)

    await session.flush()
    ordered = sorted(
        by_uid.values(),
        key=lambda b: (0 if b.emby_user_id in admin_uids else 1, b.emby_user_name.lower(), b.emby_user_id),
    )
    return ordered


async def _sync_wish_collection_poster(
    emby_client: EmbyClient,
    *,
    collection_id: str,
    display_name: str,
    item_count: int,
    changed: bool,
    redis: Any = None,
) -> dict[str, Any]:
    """Maintain empty default cover vs Emby native collage automatically as membership changes."""
    cid = str(collection_id or "").strip()
    if not cid:
        return {"ok": False, "updated": False}
    prev_fp = await get_poster_fingerprint(cid, redis=redis)
    if item_count <= 0:
        default_fp = compute_wish_default_poster_fingerprint(display_name)
        if prev_fp == default_fp and await emby_client.has_primary_image(cid):
            return {"ok": True, "updated": False, "mode": "wish_default"}
        try:
            jpeg_bytes = await asyncio.to_thread(render_douban_wish_default_poster, display_name)
            upload_res = await emby_client.upload_item_primary_image(
                cid,
                jpeg_bytes,
                content_type="image/jpeg",
            )
            if upload_res.get("ok"):
                await set_poster_fingerprint(cid, default_fp, redis=redis)
            return {
                "ok": bool(upload_res.get("ok")),
                "updated": bool(upload_res.get("uploaded")),
                "mode": "wish_default",
            }
        except Exception as exc:  # noqa: BLE001
            logger.debug("Wish default poster upload skipped cid=%s: %s", cid, exc)
            return {"ok": False, "updated": False, "mode": "wish_default"}

    was_default = is_wish_default_poster_fingerprint(prev_fp)
    if was_default:
        try:
            await emby_client.delete_item_primary_image(cid)
        except Exception:  # noqa: BLE001
            pass
    refresh_res = await emby_client.refresh_native_collection_poster(
        collection_id=cid,
        force_refresh=bool(changed or was_default),
    )
    if prev_fp != "emby_native":
        await set_poster_fingerprint(cid, "emby_native", redis=redis)
    return {
        "ok": bool(refresh_res.get("ok", True)),
        "updated": bool(refresh_res.get("refreshed") or was_default),
        "mode": "emby_native",
    }


async def _is_binding_dirty(
    session: AsyncSession,
    binding: DoubanWishBinding,
    *,
    playable_by_id: dict[str, MediaItem],
    playable_by_tmdb: dict[tuple[str, str], MediaItem],
    now: datetime,
) -> bool:
    if not str(binding.emby_collection_id or "").strip():
        return True
    if not binding.douban_user_id:
        return False
    items = list(
        (
            await session.execute(
                select(DoubanWishItem).where(
                    DoubanWishItem.emby_user_id == binding.emby_user_id,
                    DoubanWishItem.douban_user_id == binding.douban_user_id,
                )
            )
        ).scalars().all()
    )
    if not items:
        return False
    _refresh_local_media_links(items, playable_by_id, playable_by_tmdb)
    for wish in items:
        if wish.status == "active" and wish.media_item_id and not wish.in_emby_collection:
            last_try = _aware_utc(wish.emby_synced_at)
            if last_try is None or now - last_try >= _EMBY_DIRTY_RETRY_INTERVAL:
                return True
        if wish.status == "removed" and wish.in_emby_collection and binding.sync_removals:
            return True
    return False


async def reconcile_douban_wish_emby_collection(
    session: AsyncSession,
    settings: Settings,
    *,
    emby: EmbyClient | None = None,
    redis: Any = None,
    only_if_dirty: bool = False,
    notify_new_ready: bool = False,
    emby_user_id: str | None = None,
) -> dict[str, Any]:
    """Reconcile per-Emby-user Douban Wish BoxSets, empty default covers, proxy ownership, and ordering."""
    display_name = wish_display_name(settings)
    emby_client = emby or EmbyClient(settings)
    if not emby_client.enabled:
        return {
            "ok": False,
            "skipped": True,
            "collection_name": display_name,
            "message": "未配置 Emby，跳过合集同步",
        }

    target_uid_filter = str(emby_user_id or "").strip() or None
    now = datetime.now(timezone.utc)
    playable_by_id, playable_by_tmdb = await _load_playable_media_maps(session)

    # Zero-HTTP fast path for periodic dirty checks when bindings are already provisioned and clean.
    if only_if_dirty:
        existing_bindings = list(
            (
                await session.execute(
                    select(DoubanWishBinding).order_by(DoubanWishBinding.created_at.asc())
                )
            ).scalars().all()
        )
        if existing_bindings:
            scoped = (
                [b for b in existing_bindings if b.emby_user_id == target_uid_filter]
                if target_uid_filter
                else existing_bindings
            )
            any_dirty = False
            for binding in scoped:
                if await _is_binding_dirty(
                    session,
                    binding,
                    playable_by_id=playable_by_id,
                    playable_by_tmdb=playable_by_tmdb,
                    now=now,
                ):
                    any_dirty = True
                    break
            if not any_dirty:
                in_col_total = int(
                    len(
                        (
                            await session.execute(
                                select(DoubanWishItem.id).where(
                                    DoubanWishItem.status == "active",
                                    DoubanWishItem.in_emby_collection.is_(True),
                                )
                            )
                        ).scalars().all()
                    )
                )
                return {
                    "ok": True,
                    "skipped": True,
                    "collection_name": display_name,
                    "added": 0,
                    "removed": 0,
                    "in_emby_collection": in_col_total,
                    "message": "Emby 合集已是最新状态",
                }

    bindings = await ensure_emby_user_bindings(
        session, settings, emby=emby_client, refresh_users=True
    )
    if not bindings:
        return {
            "ok": True,
            "skipped": True,
            "collection_name": display_name,
            "added": 0,
            "removed": 0,
            "in_emby_collection": 0,
            "message": "未发现活跃的 Emby 用户，跳过想看合集同步",
        }

    scoped_bindings = (
        [b for b in bindings if b.emby_user_id == target_uid_filter]
        if target_uid_filter
        else list(bindings)
    )
    if target_uid_filter and not scoped_bindings:
        return {
            "ok": False,
            "collection_name": display_name,
            "message": f"指定的 Emby 用户不存在：{target_uid_filter}",
        }

    admin_user = await emby_client.resolve_target_user("")
    admin_uid = admin_user["id"] if admin_user else ""

    try:
        index = await emby_client.build_primary_item_index(user_id=admin_uid or None)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to build Emby primary item index: %s", exc)
        return {
            "ok": False,
            "collection_name": display_name,
            "message": f"读取 Emby 媒体库条目失败：{exc}",
        }

    by_sw = index["by_streamweave"]
    by_tmdb = index["by_tmdb"]
    bootstrap_item_id = next(iter(by_sw.values()), None) or next(iter(by_tmdb.values()), None)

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

    # Check if there is an untagged legacy shared BoxSet (e.g. "豆瓣想看") waiting to be claimed once.
    unclaimed_legacy_boxset_id: str | None = None
    claimed_collection_ids = {
        str(b.emby_collection_id or "").strip()
        for b in bindings
        if str(b.emby_collection_id or "").strip()
    }
    if any(not b.emby_collection_id and b.douban_user_id for b in scoped_bindings):
        try:
            existing_cols = await emby_client.list_collections(preferred_user_id=admin_uid)
            for col in existing_cols:
                cid = str(col.get("id") or "").strip()
                cname = str(col.get("name") or "").strip()
                ctags = [str(t).lower() for t in (col.get("tags") or [])]
                if (
                    cid
                    and cid not in claimed_collection_ids
                    and cname == display_name
                    and not any(t.startswith(WISH_OWNER_TAG_PREFIX) for t in ctags)
                ):
                    unclaimed_legacy_boxset_id = cid
                    break
        except Exception:  # noqa: BLE001
            pass

    total_added = 0
    total_removed = 0
    total_in_collection = 0
    any_created = False
    all_ok = True
    first_collection_id: str | None = None
    first_user_name: str | None = None
    first_view_visible: bool | None = None
    per_binding_results: list[dict[str, Any]] = []

    for binding in scoped_bindings:
        owner_tag = wish_owner_tag(binding.emby_user_id)
        target_col_name = internal_wish_collection_name(display_name, binding.emby_user_name)

        # Claim legacy untagged BoxSet for the first bound Emby user without a persisted collection_id.
        claim_col_id = str(binding.emby_collection_id or "").strip() or None
        claimed_legacy = False
        if claim_col_id is None and binding.douban_user_id and unclaimed_legacy_boxset_id:
            claim_col_id = unclaimed_legacy_boxset_id
            unclaimed_legacy_boxset_id = None
            claimed_legacy = True

        items: list[DoubanWishItem] = []
        if binding.douban_user_id:
            items = list(
                (
                    await session.execute(
                        select(DoubanWishItem)
                        .where(
                            DoubanWishItem.emby_user_id == binding.emby_user_id,
                            DoubanWishItem.douban_user_id == binding.douban_user_id,
                        )
                        .order_by(
                            DoubanWishItem.wish_at.desc().nullslast(),
                            DoubanWishItem.created_at.desc(),
                        )
                    )
                ).scalars().all()
            )
            _refresh_local_media_links(items, playable_by_id, playable_by_tmdb)

        desired_emby_ids: list[str] = []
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
                else:
                    wish.emby_synced_at = now
            elif wish.status == "removed":
                if binding.sync_removals and (wish.in_emby_collection or wish.emby_item_id):
                    emby_id = wish.emby_item_id or _lookup_emby_id(wish)
                    if emby_id:
                        remove_candidate_ids.add(emby_id)
            elif wish.status == "active" and not wish.media_item_id and wish.in_emby_collection:
                wish.in_emby_collection = False

        # Unbound users always keep an empty personal Wish BoxSet (0 movies + default cover).
        is_unbound = not bool(binding.douban_user_id)
        sync_kwargs: dict[str, Any] = {
            "collection_name": target_col_name,
            "desired_item_ids": [] if is_unbound else desired_emby_ids,
            "remove_candidate_ids": (
                set() if is_unbound else (remove_candidate_ids if binding.sync_removals else set())
            ),
            "preferred_user_id": admin_uid,
            "prune_unlisted": is_unbound,
            "collection_id": claim_col_id,
            "owner_tag": owner_tag,
            "allow_empty": True,
            "bootstrap_item_id": bootstrap_item_id,
        }
        try:
            sig = inspect.signature(emby_client.sync_collection_items)
            accepts_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            if not accepts_var_kw:
                sync_kwargs = {k: v for k, v in sync_kwargs.items() if k in sig.parameters}
        except (TypeError, ValueError):
            pass
        sync_res = await emby_client.sync_collection_items(**sync_kwargs)
        if not sync_res.get("ok"):
            all_ok = False
            per_binding_results.append(
                {
                    "emby_user_id": binding.emby_user_id,
                    "emby_user_name": binding.emby_user_name,
                    "ok": False,
                    "message": sync_res.get("message") or "Emby 合集同步失败",
                }
            )
            continue

        resolved_col_id = str(sync_res.get("collection_id") or "").strip()
        if resolved_col_id:
            if claimed_legacy or (
                binding.emby_collection_name and binding.emby_collection_name != target_col_name
            ):
                try:
                    await emby_client.rename_collection(
                        resolved_col_id,
                        target_col_name,
                        user_id=admin_uid or None,
                    )
                except Exception:  # noqa: BLE001
                    logger.debug("Best-effort wish collection rename skipped cid=%s", resolved_col_id)
            binding.emby_collection_id = resolved_col_id
            binding.emby_collection_name = target_col_name

        active_emby_set = set(sync_res.get("active_item_ids") or [])
        newly_added_wishes: list[DoubanWishItem] = []

        for wish in items:
            if wish.status == "active" and wish.media_item_id and wish.emby_item_id in active_emby_set:
                if wish.id in previously_not_in_collection:
                    newly_added_wishes.append(wish)
                wish.in_emby_collection = True
                wish.emby_synced_at = now
            elif wish.status == "removed" and binding.sync_removals:
                if wish.in_emby_collection:
                    wish.in_emby_collection = False
                    wish.emby_synced_at = now

        binding_in_col = sum(1 for w in items if w.status == "active" and w.in_emby_collection)
        total_in_collection += binding_in_col
        total_added += int(sync_res.get("added") or 0)
        total_removed += int(sync_res.get("removed") or 0)
        if sync_res.get("created"):
            any_created = True
        if first_collection_id is None and resolved_col_id:
            first_collection_id = resolved_col_id
        if first_user_name is None:
            first_user_name = binding.emby_user_name or sync_res.get("user_name")
        if first_view_visible is None and sync_res.get("collections_view_visible") is not None:
            first_view_visible = sync_res.get("collections_view_visible")

        if resolved_col_id:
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
                        collection_id=resolved_col_id,
                        collection_name=display_name,
                        kind=wish_order_kind(binding.emby_user_id),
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
            poster_res = await _sync_wish_collection_poster(
                emby_client,
                collection_id=resolved_col_id,
                display_name=display_name,
                item_count=int(sync_res.get("total") or 0),
                changed=changed,
                redis=redis,
            )
        else:
            poster_res = {"ok": False, "updated": False}

        if notify_new_ready and newly_added_wishes:
            try:
                titles = [w.title for w in newly_added_wishes[:10]]
                first = newly_added_wishes[0]
                first_item = playable_by_id.get(first.media_item_id or "")
                user_label = binding.emby_user_name or binding.emby_user_id
                await send_ingest_summary_notification(
                    session,
                    titles=titles,
                    total_new=len(newly_added_wishes),
                    source_label=f"豆瓣想看（{user_label}）· 已同步至合集「{display_name}」",
                    poster_item_id=first.media_item_id,
                    poster_path=first_item.poster_path if first_item else None,
                )
            except Exception:  # noqa: BLE001
                logger.debug("Best-effort Douban wish ready notification skipped", exc_info=True)

        per_binding_results.append(
            {
                "emby_user_id": binding.emby_user_id,
                "emby_user_name": binding.emby_user_name,
                "bound": bool(binding.douban_user_id),
                "collection_id": resolved_col_id or None,
                "collection_name": target_col_name,
                "ok": True,
                "added": int(sync_res.get("added") or 0),
                "removed": int(sync_res.get("removed") or 0),
                "total": int(sync_res.get("total") or 0),
                "in_emby_collection": binding_in_col,
                "poster": poster_res,
            }
        )

    await session.flush()

    # Publish full wish ownership map to Redis and keep non-admin BlockedTags & root ordering aligned.
    owners: list[WishCollectionOwner] = []
    owner_tags_by_user: dict[str, str] = {}
    for binding in bindings:
        cid = str(binding.emby_collection_id or "").strip()
        tag = wish_owner_tag(binding.emby_user_id)
        if tag:
            owner_tags_by_user[binding.emby_user_id] = tag
        if cid:
            owners.append(
                WishCollectionOwner(
                    collection_id=cid,
                    owner_user_id=binding.emby_user_id,
                    display_name=display_name,
                    updated_at=int(time.time()),
                )
            )

    try:
        await publish_wish_owners(owners, redis=redis)
    except Exception:  # noqa: BLE001
        logger.debug("Best-effort wish_owners Redis publish skipped", exc_info=True)

    try:
        await emby_client.sync_wish_blocked_tags(owner_tags_by_user)
    except Exception:  # noqa: BLE001
        logger.debug("Best-effort Emby wish BlockedTags sync skipped", exc_info=True)

    try:
        from internal.discovery.douban_collections import publish_boxsets_root_order

        await publish_boxsets_root_order(settings, emby=emby_client, redis=redis)
    except Exception:  # noqa: BLE001
        logger.debug("Best-effort BoxSets root order publish skipped", exc_info=True)

    try:
        await emby_client.refresh_collections_view_poster(force_refresh=any_created)
    except Exception:  # noqa: BLE001
        logger.debug("Best-effort Emby collections view poster refresh skipped", exc_info=True)

    try:
        await emby_client.ensure_collections_view_first()
    except Exception:  # noqa: BLE001
        logger.debug("Best-effort Emby collections ordering skipped", exc_info=True)

    return {
        "ok": all_ok,
        "created": any_created,
        "collection_id": first_collection_id,
        "collection_name": display_name,
        "user_name": first_user_name,
        "added": total_added,
        "removed": total_removed,
        "in_emby_collection": total_in_collection,
        "collections_view_visible": first_view_visible,
        "bindings": per_binding_results,
        "message": (
            f"已同步 {len(per_binding_results)} 个 Emby 用户的「{display_name}」合集"
            f"（新增 {total_added}，移出 {total_removed}，当前共 {total_in_collection} 部）"
            if all_ok
            else "部分 Emby 用户豆瓣想看合集同步失败，请查看详情"
        ),
    }


async def _sync_single_account(
    session: AsyncSession,
    *,
    emby_user_id: str,
    emby_user_name: str,
    douban_user_id: str,
    cookie: str,
    auto_subscribe: bool,
    sync_removals: bool,
    max_items: int,
    tmdb_client: TMDBClient,
    douban_client: DoubanClient,
    playable_by_id: dict[str, MediaItem],
    playable_by_tmdb: dict[tuple[str, str], MediaItem],
    report: Callable[[str, int, int], Awaitable[None]],
    result: DoubanWishSyncResult,
) -> dict[str, Any]:
    """Fetch, TMDB-match, and update watchlist links for one (emby_user_id, douban_user_id) pair."""
    user_label = emby_user_name or emby_user_id or douban_user_id
    per_summary: dict[str, Any] = {
        "emby_user_id": emby_user_id,
        "emby_user_name": emby_user_name,
        "douban_user_id": douban_user_id,
        "ok": True,
        "fetched": 0,
        "created": 0,
        "restored": 0,
        "removed": 0,
        "matched_new": 0,
        "match_failed": 0,
        "subscribed_new": 0,
        "unsubscribed": 0,
        "active_total": 0,
        "in_library": 0,
        "watching": 0,
        "unmatched": 0,
        "channel": "",
        "error": None,
    }

    await report(f"正在抓取 {user_label} 的豆瓣「想看」清单", 0, 0)
    inc_key = auth_incident_key(emby_user_id)
    try:
        fetched_result = await douban_client.user_wish_list(
            douban_user_id,
            cookie=cookie,
            limit=max_items,
        )
    except DoubanAuthError as exc:
        msg = str(exc)
        title = (
            f"豆瓣想看抓取受限或 Cookie 已失效（{emby_user_name}）"
            if emby_user_id and emby_user_name
            else "豆瓣想看抓取受限或 Cookie 已失效"
        )
        message = (
            f"Emby 用户「{emby_user_name}」的豆瓣想看抓取失败：{msg}。请前往「豆瓣想看」重新扫码绑定或更新 Cookie。"
            if emby_user_id and emby_user_name
            else f"{msg}。请前往「系统设置 → 豆瓣想看」更新豆瓣 Cookie 或确认主页公开权限。"
        )
        await record_incident(
            session,
            kind="douban_auth_failed",
            dedup_key=inc_key,
            fingerprint=msg[:120],
            severity="warning",
            title=title,
            message=message,
            context={
                "emby_user_id": emby_user_id or None,
                "emby_user_name": emby_user_name or None,
                "douban_user_id": douban_user_id,
            },
            action_path="/douban-wish" if emby_user_id else "/settings?section=douban_wish",
        )
        await session.flush()
        result.errors.append(f"{user_label}：{msg}" if emby_user_id else msg)
        per_summary["ok"] = False
        per_summary["error"] = msg
        return per_summary

    existing_rows = list(
        (
            await session.execute(
                select(DoubanWishItem).where(
                    DoubanWishItem.emby_user_id == emby_user_id,
                    DoubanWishItem.douban_user_id == douban_user_id,
                )
            )
        ).scalars().all()
    )
    existing_by_douban_id = {row.douban_id: row for row in existing_rows}
    existing_active_count = sum(1 for row in existing_rows if row.status == "active")

    if (
        len(fetched_result.items) == 0
        and existing_active_count >= 5
        and not fetched_result.is_complete_snapshot
    ):
        msg = f"{user_label}：豆瓣返回空想看列表且未确认完整快照，已保护现有合集不被清空"
        result.warnings.append(msg)
        per_summary["error"] = msg
        return per_summary

    await resolve_incident(session, inc_key, reset_fingerprint=True)
    if inc_key != _AUTH_INCIDENT_KEY:
        await resolve_incident(session, _AUTH_INCIDENT_KEY, reset_fingerprint=True)

    result.channel = fetched_result.channel or result.channel
    result.is_complete_snapshot = result.is_complete_snapshot or fetched_result.is_complete_snapshot
    result.fetched += len(fetched_result.items)
    result.warnings.extend(fetched_result.warnings)
    per_summary["channel"] = fetched_result.channel
    per_summary["fetched"] = len(fetched_result.items)

    now = datetime.now(timezone.utc)
    seen_douban_ids: set[str] = set()
    for entry in fetched_result.items:
        seen_douban_ids.add(entry.douban_id)
        row = existing_by_douban_id.get(entry.douban_id)
        if row is None:
            row = DoubanWishItem(
                emby_user_id=emby_user_id,
                douban_user_id=douban_user_id,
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
            per_summary["created"] += 1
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
                per_summary["restored"] += 1

    removal_guard_key = f"douban_wish_removal_guard:{emby_user_id}:{douban_user_id}"
    if fetched_result.is_complete_snapshot:
        missing_active = [
            row
            for row in existing_rows
            if row.status == "active" and row.douban_id not in seen_douban_ids
        ]
        needs_two_step_guard = (
            existing_active_count >= 5
            and len(missing_active) > 0
            and (
                len(missing_active) >= existing_active_count
                or (len(missing_active) * 2) >= existing_active_count
            )
        )
        guard_row = await session.get(SystemSetting, removal_guard_key)
        allow_removal = True
        if needs_two_step_guard:
            import hashlib

            missing_sig = hashlib.sha256(
                ",".join(sorted(r.douban_id for r in missing_active)).encode("utf-8")
            ).hexdigest()[:16]
            prev_sig = ""
            if guard_row is not None and guard_row.value:
                try:
                    prev_sig = str(json.loads(guard_row.value).get("signature") or "")
                except (TypeError, ValueError, AttributeError):
                    prev_sig = ""
            if prev_sig != missing_sig:
                allow_removal = False
                guard_payload = json.dumps(
                    {
                        "signature": missing_sig,
                        "missing_count": len(missing_active),
                        "active_count": existing_active_count,
                        "recorded_at": now.isoformat(),
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                if guard_row is None:
                    session.add(SystemSetting(key=removal_guard_key, value=guard_payload))
                else:
                    guard_row.value = guard_payload
                msg = (
                    f"{user_label}：检测到想看数量骤降（待移出 {len(missing_active)}/{existing_active_count} 部），"
                    "为防止豆瓣异常误清空本次已拦截，下次同步若仍确认缺失将自动执行移出"
                )
                result.warnings.append(msg)
            elif guard_row is not None:
                guard_row.value = ""
        elif guard_row is not None and guard_row.value:
            guard_row.value = ""

        if allow_removal:
            for row in missing_active:
                row.status = "removed"
                row.removed_at = now
                result.removed += 1
                per_summary["removed"] += 1

    await session.flush()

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
        await report(f"正在匹配 {user_label} 的 TMDB 影片身份（待匹配 {len(to_match)} 部）", 0, len(to_match))
        semaphore = asyncio.Semaphore(6)

        async def _match_one(row: DoubanWishItem) -> tuple[DoubanWishItem, dict | None, str | None, str | None]:
            async with semaphore:
                matched, inferred_type, err = await _resolve_wish_to_tmdb(
                    tmdb_client,
                    douban_client,
                    row,
                    cookie=cookie,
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
                per_summary["matched_new"] += 1
            else:
                row.match_attempts = int(row.match_attempts or 0) + 1
                row.match_status = "unmatched"
                row.match_error = err or "未找到匹配的 TMDB 条目"
                row.next_match_at = now + _match_backoff_delay(row.match_attempts)
                result.match_failed += 1
                per_summary["match_failed"] += 1
            if idx % 10 == 0 or idx == len(outcomes):
                await report(f"正在匹配 {user_label} 的 TMDB 影片身份 {idx}/{len(outcomes)}", idx, len(outcomes))

    _refresh_local_media_links(existing_rows, playable_by_id, playable_by_tmdb)

    if auto_subscribe:
        pending_sub_rows = [
            row
            for row in existing_rows
            if row.status == "active"
            and row.match_status == "matched"
            and row.tmdb_id
            and row.media_type is not None
            and row.media_item_id is None
        ]
        target_map: dict[tuple[MediaType, str], CatalogTarget] = {}
        watch_map: dict[str, WatchlistEntry] = {}
        if pending_sub_rows:
            tmdb_ids = sorted({str(row.tmdb_id) for row in pending_sub_rows if row.tmdb_id})
            for idx in range(0, len(tmdb_ids), 500):
                chunk = tmdb_ids[idx : idx + 500]
                for found_target in (
                    await session.execute(
                        select(CatalogTarget).where(CatalogTarget.tmdb_id.in_(chunk))
                    )
                ).scalars().all():
                    if found_target.tmdb_id:
                        target_map[(found_target.media_type, str(found_target.tmdb_id))] = found_target
            target_ids = [t.id for t in target_map.values()]
            for idx in range(0, len(target_ids), 500):
                chunk = target_ids[idx : idx + 500]
                for found_watch in (
                    await session.execute(
                        select(WatchlistEntry).where(WatchlistEntry.target_id.in_(chunk))
                    )
                ).scalars().all():
                    watch_map[found_watch.target_id] = found_watch

            missing_detail_keys: list[tuple[str, str]] = []
            seen_detail_keys: set[tuple[str, str]] = set()
            for row in pending_sub_rows:
                tkey = (row.media_type, str(row.tmdb_id))
                if tkey in target_map:
                    continue
                dkey = (tmdb_media_type(row.media_type), str(row.tmdb_id))
                if dkey not in seen_detail_keys:
                    seen_detail_keys.add(dkey)
                    missing_detail_keys.append(dkey)

            prefetched_details: dict[tuple[str, str], dict | Exception] = {}
            if missing_detail_keys:
                details_many_fn = getattr(tmdb_client, "details_many", None)
                if callable(details_many_fn):
                    prefetched_details = await details_many_fn(
                        missing_detail_keys, concurrency=8
                    )
                else:
                    detail_sem = asyncio.Semaphore(6)

                    async def _fetch_detail(dk: tuple[str, str]) -> tuple[tuple[str, str], dict | Exception]:
                        async with detail_sem:
                            try:
                                return dk, await tmdb_client.details(dk[0], dk[1])
                            except Exception as exc:  # noqa: BLE001
                                return dk, exc

                    for dk, val in await asyncio.gather(
                        *(_fetch_detail(dk) for dk in missing_detail_keys)
                    ):
                        prefetched_details[dk] = val

            for row in pending_sub_rows:
                tkey = (row.media_type, str(row.tmdb_id))
                target = target_map.get(tkey)
                existing_watch = watch_map.get(target.id) if target is not None else None
                if existing_watch is not None:
                    row.watchlist_entry_id = existing_watch.id
                    continue

                details: dict[str, Any] = {"title": row.title, "name": row.title}
                if row.year:
                    details["release_date"] = f"{row.year}-01-01"
                    details["first_air_date"] = f"{row.year}-01-01"
                if target is None:
                    dkey = (tmdb_media_type(row.media_type), str(row.tmdb_id))
                    fetched_val = prefetched_details.get(dkey)
                    if isinstance(fetched_val, dict) and fetched_val:
                        details = fetched_val
                    elif isinstance(fetched_val, httpx.HTTPError):
                        result.warnings.append(
                            f"《{row.title}》获取 TMDB 详情失败，已按基础片名加入追更（{type(fetched_val).__name__}）"
                        )
                    elif isinstance(fetched_val, Exception):
                        raise fetched_val
                try:
                    entry, new_target = await subscribe(
                        session,
                        tmdb_id=row.tmdb_id,
                        media_type=row.media_type,
                        details=details,
                    )
                    target_map[tkey] = new_target
                    watch_map[new_target.id] = entry
                    row.watchlist_entry_id = entry.id
                    row.managed_watchlist = True
                    result.subscribed_new += 1
                    per_summary["subscribed_new"] += 1
                except ValueError as exc:
                    result.errors.append(f"《{row.title}》加入追更失败：{exc}")

    if sync_removals:
        for row in existing_rows:
            if row.status != "removed" or not row.managed_watchlist or not row.watchlist_entry_id:
                continue
            can_unsub = await _can_unsubscribe_wish_entry(
                session,
                row.watchlist_entry_id,
                excluding_wish_id=row.id,
            )
            if can_unsub:
                entry = await session.get(WatchlistEntry, row.watchlist_entry_id)
                if entry is not None:
                    target = await session.get(CatalogTarget, entry.target_id)
                    if target is not None and target.status != CatalogTargetStatus.matched:
                        await unsubscribe(session, entry, target)
                        result.unsubscribed += 1
                        per_summary["unsubscribed"] += 1
            row.managed_watchlist = False
            row.watchlist_entry_id = None

    await session.flush()

    active_rows = [row for row in existing_rows if row.status == "active"]
    per_summary["active_total"] = len(active_rows)
    per_summary["in_library"] = sum(1 for row in active_rows if row.media_item_id)
    per_summary["unmatched"] = sum(
        1 for row in active_rows if row.match_status != "matched" or not row.tmdb_id
    )
    per_summary["watching"] = sum(
        1
        for row in active_rows
        if row.match_status == "matched" and row.tmdb_id and not row.media_item_id
    )
    return per_summary


async def sync_douban_wish(
    session: AsyncSession,
    settings: Settings,
    *,
    tmdb: TMDBClient | None = None,
    douban: DoubanClient | None = None,
    emby: EmbyClient | None = None,
    redis: Any = None,
    emby_user_id: str | None = None,
    progress_callback: Callable[[str, int, int], Awaitable[None]] | None = None,
) -> DoubanWishSyncResult:
    """Run personal Douban wish list synchronization for one or all Emby user bindings."""
    display_name = wish_display_name(settings)
    result = DoubanWishSyncResult(collection_name=display_name)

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

    bindings = await ensure_emby_user_bindings(
        session, settings, emby=emby_client, refresh_users=True
    )
    target_uid_filter = str(emby_user_id or "").strip() or None
    if target_uid_filter:
        scoped_bindings = [b for b in bindings if b.emby_user_id == target_uid_filter]
        if not scoped_bindings:
            result.errors.append(f"指定的 Emby 用户不存在：{target_uid_filter}")
            result.phase = result.errors[0]
            return result
    else:
        scoped_bindings = list(bindings)

    playable_by_id, playable_by_tmdb = await _load_playable_media_maps(session)

    # Legacy fallback when Emby is not configured or unreachable and no per-user bindings exist yet.
    if not scoped_bindings:
        raw_uid = str(settings.douban_user_id or "").strip()
        if not raw_uid:
            result.skipped = True
            result.phase = "尚未绑定任何 Emby 用户的豆瓣账号，已跳过同步"
            return result
        try:
            legacy_uid = normalize_douban_user_id(raw_uid)
        except ValueError as exc:
            result.errors.append(str(exc))
            result.phase = str(exc)
            return result

        per = await _sync_single_account(
            session,
            emby_user_id="",
            emby_user_name="",
            douban_user_id=legacy_uid,
            cookie=settings.douban_cookie,
            auto_subscribe=bool(settings.douban_wish_auto_subscribe),
            sync_removals=bool(settings.douban_wish_sync_removals),
            max_items=int(settings.douban_wish_max_items or 500),
            tmdb_client=tmdb_client,
            douban_client=douban_client,
            playable_by_id=playable_by_id,
            playable_by_tmdb=playable_by_tmdb,
            report=report,
            result=result,
        )
        result.per_user.append(per)
        if result.subscribed_new > 0:
            await request_task_run(session, "catalog_supplement")
        result.active_total = int(per["active_total"])
        result.in_library = int(per["in_library"])
        result.watching = int(per["watching"])
        result.unmatched = int(per["unmatched"])
        result.phase = (
            "豆瓣想看认证失效或触发风控"
            if not per["ok"]
            else f"同步完成：想看 {result.active_total} 部，追更中 {result.watching} 部"
        )
        await session.flush()
        return result

    bound_targets = [b for b in scoped_bindings if str(b.douban_user_id or "").strip()]
    now = datetime.now(timezone.utc)
    for binding in bound_targets:
        raw_douban_uid = str(binding.douban_user_id or "").strip()
        try:
            douban_uid = normalize_douban_user_id(raw_douban_uid)
        except ValueError as exc:
            msg = f"{binding.emby_user_name}：{exc}"
            result.errors.append(msg)
            binding.last_sync_status = "error"
            binding.last_sync_error = str(exc)
            continue

        cookie = decrypt_binding_cookie(binding)
        per = await _sync_single_account(
            session,
            emby_user_id=binding.emby_user_id,
            emby_user_name=binding.emby_user_name,
            douban_user_id=douban_uid,
            cookie=cookie,
            auto_subscribe=bool(binding.auto_subscribe),
            sync_removals=bool(binding.sync_removals),
            max_items=int(binding.max_items or settings.douban_wish_max_items or 500),
            tmdb_client=tmdb_client,
            douban_client=douban_client,
            playable_by_id=playable_by_id,
            playable_by_tmdb=playable_by_tmdb,
            report=report,
            result=result,
        )
        binding.last_synced_at = now
        binding.last_sync_status = "success" if per["ok"] else "error"
        binding.last_sync_error = per["error"]
        binding.last_sync_summary = json.dumps(per, ensure_ascii=False, separators=(",", ":"))
        result.per_user.append(per)

    if result.subscribed_new > 0:
        await request_task_run(session, "catalog_supplement")

    await session.flush()

    # Always reconcile Emby collections so both bound users' movies and unbound users' empty covers stay synced.
    if emby_client.enabled:
        await report("正在同步 Emby「豆瓣想看」合集", 1, 1)
        emby_sync = await reconcile_douban_wish_emby_collection(
            session,
            settings,
            emby=emby_client,
            redis=redis,
            only_if_dirty=False,
            notify_new_ready=False,
            emby_user_id=target_uid_filter,
        )
        result.emby_ok = bool(emby_sync.get("ok"))
        result.emby_message = str(emby_sync.get("message") or "")
        result.emby_added = int(emby_sync.get("added") or 0)
        result.emby_removed = int(emby_sync.get("removed") or 0)
        result.emby_user_name = emby_sync.get("user_name")
        result.collections_view_visible = emby_sync.get("collections_view_visible")
        if not result.emby_ok and not emby_sync.get("skipped"):
            result.errors.append(result.emby_message or "Emby 合集同步失败")

    # Aggregate final counts across scoped bound users.
    scoped_uids = [b.emby_user_id for b in bound_targets]
    active_rows: list[DoubanWishItem] = []
    if scoped_uids:
        active_rows = list(
            (
                await session.execute(
                    select(DoubanWishItem).where(
                        DoubanWishItem.emby_user_id.in_(scoped_uids),
                        DoubanWishItem.status == "active",
                    )
                )
            ).scalars().all()
        )
    result.active_total = len(active_rows)
    result.in_library = sum(1 for row in active_rows if row.media_item_id)
    result.in_emby_collection = sum(1 for row in active_rows if row.in_emby_collection)
    result.unmatched = sum(
        1 for row in active_rows if row.match_status != "matched" or not row.tmdb_id
    )
    result.watching = sum(
        1
        for row in active_rows
        if row.match_status == "matched" and row.tmdb_id and not row.media_item_id
    )

    if not bound_targets:
        result.phase = f"已为 {len(scoped_bindings)} 位 Emby 用户就绪空「{display_name}」合集（暂未绑定豆瓣账号）"
    else:
        result.phase = (
            f"同步完成（{len(bound_targets)} 位已绑定用户）：想看 {result.active_total} 部，"
            f"已入合集 {result.in_emby_collection} 部，"
            f"追更中 {result.watching} 部"
            + (f"，待匹配 {result.unmatched} 部" if result.unmatched else "")
        )
    await session.flush()
    return result


async def unbind_douban_wish_binding(
    session: AsyncSession,
    settings: Settings,
    emby_user_id: str,
    *,
    emby: EmbyClient | None = None,
    redis: Any = None,
) -> dict[str, Any]:
    """Unbind a Douban account from an Emby user, safely clearing their personal Wish BoxSet to empty."""
    uid = str(emby_user_id or "").strip()
    binding = (
        await session.execute(
            select(DoubanWishBinding).where(DoubanWishBinding.emby_user_id == uid)
        )
    ).scalar_one_or_none()
    if binding is None:
        return {"ok": False, "message": "未找到该 Emby 用户的豆瓣想看绑定"}

    old_douban_uid = str(binding.douban_user_id or "").strip()
    now = datetime.now(timezone.utc)
    items = list(
        (
            await session.execute(
                select(DoubanWishItem).where(DoubanWishItem.emby_user_id == uid)
            )
        ).scalars().all()
    )
    unsubscribed = 0
    for row in items:
        if row.status == "active":
            row.status = "removed"
            row.removed_at = now
        row.in_emby_collection = False
        if row.managed_watchlist and row.watchlist_entry_id:
            if await _can_unsubscribe_wish_entry(
                session, row.watchlist_entry_id, excluding_wish_id=row.id
            ):
                entry = await session.get(WatchlistEntry, row.watchlist_entry_id)
                if entry is not None:
                    target = await session.get(CatalogTarget, entry.target_id)
                    if target is not None and target.status != CatalogTargetStatus.matched:
                        await unsubscribe(session, entry, target)
                        unsubscribed += 1
            row.managed_watchlist = False
            row.watchlist_entry_id = None

    binding.douban_user_id = None
    binding.douban_nickname = None
    binding.douban_cookie_encrypted = None
    binding.last_sync_status = None
    binding.last_sync_error = None
    binding.last_sync_summary = None

    # Clear matching legacy global settings so future discovery won't re-migrate the unbound account.
    if old_douban_uid:
        legacy_uid_row = await session.get(SystemSetting, "douban_user_id")
        if legacy_uid_row is not None and str(legacy_uid_row.value or "").strip():
            try:
                norm_legacy = normalize_douban_user_id(legacy_uid_row.value)
            except ValueError:
                norm_legacy = str(legacy_uid_row.value).strip()
            if norm_legacy == old_douban_uid:
                legacy_uid_row.value = ""
                legacy_cookie_row = await session.get(SystemSetting, "douban_cookie")
                if legacy_cookie_row is not None:
                    legacy_cookie_row.value = ""

    await resolve_incident(session, auth_incident_key(uid), reset_fingerprint=True)
    await session.flush()

    emby_client = emby or EmbyClient(settings)
    emby_res: dict[str, Any] | None = None
    if emby_client.enabled:
        emby_res = await reconcile_douban_wish_emby_collection(
            session,
            settings,
            emby=emby_client,
            redis=redis,
            only_if_dirty=False,
            notify_new_ready=False,
            emby_user_id=uid,
        )

    return {
        "ok": True,
        "emby_user_id": uid,
        "emby_user_name": binding.emby_user_name,
        "unsubscribed": unsubscribed,
        "emby": emby_res,
        "message": f"已解绑「{binding.emby_user_name}」的豆瓣账号并清空其个人「豆瓣想看」合集（保留全部主库原片）",
    }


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

    auto_sub = bool(settings.douban_wish_auto_subscribe)
    if wish.emby_user_id:
        binding = (
            await session.execute(
                select(DoubanWishBinding).where(DoubanWishBinding.emby_user_id == wish.emby_user_id)
            )
        ).scalar_one_or_none()
        if binding is not None:
            auto_sub = bool(binding.auto_subscribe)

    if wish.status == "active" and wish.media_item_id is None and auto_sub:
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
            emby_user_id=wish.emby_user_id or None,
        )
    return {"wish": wish, "emby": emby_result}
