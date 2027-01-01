"""Synchronize Douban Movie Top 250 into a native Emby BoxSet collection.

Unlike the legacy mirrored STRM library, this collection directly references
primary movie library items in Emby (avoiding duplicate watch progress) while
publishing the exact 1..250 ranking metadata to Redis so ``sw-emby-proxy``
renders the collection in strict Douban rank order with ``Top {rank}. `` labels.
"""

from __future__ import annotations

import json
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.logging import get_logger
from internal.config.settings import Settings
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    ItemStatus,
    MediaItem,
)
from internal.emby.client import EmbyClient
from internal.emby.collection_order import (
    OrderedCollectionRule,
    publish_collection_order,
)

logger = get_logger(__name__)

DOUBAN_TOP250_COLLECTION_NAME = "豆瓣电影Top250"
DOUBAN_TOP250_ORDER_KIND = "douban_top250"
DOUBAN_TOP250_TITLE_PREFIX = "Top {rank}. "


def _parse_top250_rank(raw_ranks: str | None) -> int | None:
    if not raw_ranks:
        return None
    try:
        parsed = json.loads(raw_ranks)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    try:
        rank = int(parsed.get("douban_top250") or 0)
    except (TypeError, ValueError):
        return None
    return rank if rank > 0 else None


async def reconcile_douban_top250_emby_collection(
    session: AsyncSession,
    settings: Settings,
    *,
    emby: EmbyClient | None = None,
    redis: Any = None,
    collection_name: str = DOUBAN_TOP250_COLLECTION_NAME,
    title_prefix_template: str | None = None,
    primary_index: dict[str, dict] | None = None,
    refresh_poster: bool = True,
    refresh_view_poster: bool = True,
) -> dict[str, Any]:
    """Sync matched Douban Top 250 movies into an Emby collection and publish rank order."""
    emby_client = emby or EmbyClient(settings)
    if not emby_client.enabled:
        return {
            "ok": False,
            "skipped": True,
            "collection_name": collection_name,
            "message": "未配置 Emby，跳过豆瓣 Top250 合集同步",
        }

    rows = (
        await session.execute(
            select(
                CatalogTarget.id,
                CatalogTarget.tmdb_id,
                CatalogTarget.matched_media_item_id,
                CatalogTarget.collection_ranks,
                CatalogTarget.title,
            )
            .join(MediaItem, MediaItem.id == CatalogTarget.matched_media_item_id)
            .where(
                CatalogTarget.collection_ranks.contains('"douban_top250":'),
                CatalogTarget.status == CatalogTargetStatus.matched,
                CatalogTarget.matched_media_item_id.is_not(None),
                MediaItem.status == ItemStatus.active,
            )
        )
    ).all()

    ranked_targets: list[tuple[int, str, str | None, str]] = []
    for _target_id, tmdb_id, media_item_id, raw_ranks, title in rows:
        rank = _parse_top250_rank(raw_ranks)
        if rank is None or not media_item_id:
            continue
        ranked_targets.append(
            (rank, str(media_item_id), str(tmdb_id).strip() if tmdb_id else None, str(title or ""))
        )

    ranked_targets.sort(key=lambda item: (item[0], item[1]))
    if not ranked_targets:
        return {
            "ok": True,
            "skipped": True,
            "collection_name": collection_name,
            "matched_targets": 0,
            "in_collection": 0,
            "message": "暂无已入库的豆瓣 Top250 电影",
        }

    if primary_index is not None:
        index = primary_index
    else:
        target_user = await emby_client.resolve_target_user("")
        user_id = target_user["id"] if target_user else None

        try:
            index = await emby_client.build_primary_item_index(user_id=user_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to build Emby primary index for Top250 collection: %s", exc)
            return {
                "ok": False,
                "collection_name": collection_name,
                "message": f"读取 Emby 主媒体库索引失败：{exc}",
            }

    by_sw = index["by_streamweave"]
    by_tmdb = index["by_tmdb"]

    desired_emby_ids: list[str] = []
    ranks_by_emby_id: dict[str, int] = {}
    ranks_by_tmdb: dict[str, int] = {}
    missing_in_emby: list[tuple[int, str]] = []

    for rank, media_item_id, tmdb_id, title in ranked_targets:
        if tmdb_id:
            tmdb_key = f"movie:{tmdb_id}"
            ranks_by_tmdb.setdefault(tmdb_key, rank)
        emby_id = by_sw.get(media_item_id)
        if not emby_id and tmdb_id:
            emby_id = by_tmdb.get(("movie", tmdb_id))
        if not emby_id:
            missing_in_emby.append((rank, title))
            continue
        if emby_id not in ranks_by_emby_id:
            ranks_by_emby_id[emby_id] = rank
            desired_emby_ids.append(emby_id)

    sync_res = await emby_client.sync_collection_items(
        collection_name=collection_name,
        desired_item_ids=desired_emby_ids,
        remove_candidate_ids=set(),
        prune_unlisted=True,
    )
    if not sync_res.get("ok"):
        return sync_res

    effective_prefix = (
        DOUBAN_TOP250_TITLE_PREFIX
        if title_prefix_template is None
        else title_prefix_template
    )
    collection_id = str(sync_res.get("collection_id") or "").strip()
    order_published = False
    if collection_id:
        rule = OrderedCollectionRule(
            collection_id=collection_id,
            collection_name=collection_name,
            kind=DOUBAN_TOP250_ORDER_KIND,
            title_prefix_template=effective_prefix,
            ranks=ranks_by_emby_id,
            tmdb_ranks=ranks_by_tmdb,
            updated_at=int(time.time()),
        )
        try:
            order_published = await publish_collection_order(rule, redis=redis)
        except Exception:  # noqa: BLE001
            logger.warning(
                "Failed to publish Top250 collection order to Redis collection_id=%s",
                collection_id,
                exc_info=True,
            )

        changed = bool(
            sync_res.get("created")
            or int(sync_res.get("added") or 0) > 0
            or int(sync_res.get("removed") or 0) > 0
        )
        if refresh_poster:
            try:
                await emby_client.refresh_native_collection_poster(
                    collection_id=collection_id,
                    force_refresh=changed,
                )
            except Exception:  # noqa: BLE001
                logger.debug("Best-effort Top250 native poster refresh skipped", exc_info=True)

        if refresh_view_poster:
            try:
                await emby_client.refresh_collections_view_poster(
                    force_refresh=bool(sync_res.get("created")),
                )
            except Exception:  # noqa: BLE001
                logger.debug("Best-effort Emby collections view poster refresh skipped", exc_info=True)

            try:
                await emby_client.ensure_collections_view_first()
            except Exception:  # noqa: BLE001
                logger.debug("Best-effort Top250 collections ordering skipped", exc_info=True)

    return {
        **sync_res,
        "matched_targets": len(ranked_targets),
        "mapped_emby_items": len(desired_emby_ids),
        "missing_in_emby": len(missing_in_emby),
        "order_published": order_published,
    }
