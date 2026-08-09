"""Background worker with persistent progress and runtime controls."""

from __future__ import annotations

import asyncio
import json
import secrets
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Awaitable, Callable

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload

from adapters.quark.direct import DirectQuarkAdapter
from adapters.quark.factory import get_quark_adapter
from internal.catalog.quark_expand import expand_quark_shares
from internal.common.logging import get_logger, setup_logging
from internal.config.runtime import get_effective_settings
from internal.config.settings import get_settings
from internal.db.base import get_session_factory, init_db
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    DirectedSearchJob,
    DirectedSearchJobStatus,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
    TaskState,
)
from internal.discovery.hot_targets import sync_hot_targets, sync_top250_targets
from internal.discovery.directed_search import expire_directed_jobs, run_directed_search_job
from internal.discovery.anilist import sync_anime_targets
from internal.discovery.metadata_enrichment import enrich_metadata_batch
from internal.discovery.resource_audit import (
    RESOURCE_MATCH_AUDIT_KEY,
    repair_resource_match_audit,
    scan_resource_match_audit,
)
from internal.discovery.supplement import IndependentSearchClient, prefetch_search_index, supplement_catalog
from internal.discovery.search_sources import enabled_search_channels, sync_pansou_if_due
from internal.discovery.tmdb import FULL_METADATA_VERSION, TMDBClient
from internal.emby.client import EmbyClient
from internal.failures.registry import FailureRegistry
from internal.generator.catalog_generator import CatalogGenerator
from internal.monitoring import (
    TASK_DEFINITIONS,
    TASK_TIMEZONE,
    add_event,
    ensure_task_states,
    prune_events,
    recover_interrupted_tasks,
    request_task_run,
    task_next_run_at,
    task_trigger,
    update_task_progress,
)
from internal.transfer.cache_cleanup import (
    CacheCleanupConfig,
    cleanup_quark_cache,
)

setup_logging()
logger = get_logger("worker")
base_settings = get_settings()
expand_lock = asyncio.Lock()
search_index_lock = asyncio.Lock()
supplement_drain_lock = asyncio.Lock()
directed_search_lock = asyncio.Lock()
running_tasks: set[str] = set()
running_task_handles: dict[str, asyncio.Task] = {}


def _directed_search_error(exc: Exception) -> str:
    """Keep raw tracebacks in logs, but never expose SQL/metadata in the UI."""
    text = str(exc)
    if "StringDataRightTruncationError" in text or "value too long for type character varying" in text:
        return "搜索结果字段过长，已跳过该候选；请重新搜索"
    if "TimeoutError" in text or "timed out" in text.lower():
        return "搜索超时，请稍后重试"
    return "搜索失败，请稍后重试"

Operation = Callable[[], Awaitable[dict]]


async def _settings():
    factory = get_session_factory()
    async with factory() as session:
        return await get_effective_settings(session)


async def _task_paused(key: str) -> bool:
    factory = get_session_factory()
    async with factory() as session:
        await ensure_task_states(session)
        state = await session.get(TaskState, key)
        await session.commit()
        return bool(state and state.paused)


async def run_monitored(
    key: str,
    operation: Operation,
    *,
    allow_disabled: bool = False,
) -> dict:
    if key in running_tasks or (not allow_disabled and await _task_paused(key)):
        return {"skipped": True}
    running_tasks.add(key)
    current_task = asyncio.current_task()
    if current_task is not None:
        running_task_handles[key] = current_task
    started = time.monotonic()
    factory = get_session_factory()
    try:
        async with factory() as session:
            state = await session.get(TaskState, key)
            if state is None:
                await ensure_task_states(session)
                state = await session.get(TaskState, key)
            assert state is not None
            if state.paused and not allow_disabled:
                return {"skipped": True}
            state.status = "running"
            state.phase = "正在启动"
            state.completed = 0
            state.total = 0
            state.last_started_at = datetime.now(timezone.utc)
            state.last_error = None
            state.run_requested = False
            state.retry_requested = False
            state.cancel_requested = False
            await add_event(
                session, level="info", module="worker", event_type="task.started",
                task_key=key, message=f"{state.label}开始运行",
            )
            await session.commit()
        result = await operation()
        duration = max(0.001, time.monotonic() - started)
        completed = int(result.get("completed", 0))
        async with factory() as session:
            state = await update_task_progress(
                session, key, status="success", phase=str(result.get("phase") or "已完成"),
                completed=completed, total=int(result.get("total", completed)),
                success_count=int(result.get("success", completed)),
                failure_count=int(result.get("failed", 0)), duration_seconds=duration,
                finished=True,
            )
            if key == "catalog_supplement" and state.rate_per_hour:
                queue_remaining = int(result.get("queue_remaining", 0))
                state.eta_seconds = int(queue_remaining * 3600 / state.rate_per_hour)
            await add_event(
                session, level="info", module="worker", event_type="task.completed",
                task_key=key, message=f"{state.label if state else key}运行完成",
                detail={**result, "duration_seconds": round(duration, 1)},
            )
            await session.commit()
        return result
    except asyncio.CancelledError:
        async with factory() as session:
            state = await session.get(TaskState, key)
            if state is not None:
                state.status = "idle"
                state.phase = "已停止"
                state.run_requested = False
                state.retry_requested = False
                state.cancel_requested = False
                state.last_finished_at = datetime.now(timezone.utc)
                await add_event(
                    session,
                    level="warning",
                    module="worker",
                    event_type="task.stopped",
                    task_key=key,
                    message=f"{state.label}已停止",
                )
                await session.commit()
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("task failed key=%s", key)
        async with factory() as session:
            await update_task_progress(
                session, key, status="failed", phase="运行失败", last_error=str(exc), finished=True,
            )
            state = await session.get(TaskState, key)
            await add_event(
                session, level="error", module="worker", event_type="task.failed",
                task_key=key, message=f"{state.label if state else key}运行失败", detail=str(exc),
            )
            await session.commit()
        return {"failed": 1, "error": str(exc)}
    finally:
        running_tasks.discard(key)
        if running_task_handles.get(key) is current_task:
            running_task_handles.pop(key, None)


async def op_tmdb_sync() -> dict:
    settings = await _settings()
    client = TMDBClient(settings)
    if not client.configured:
        return {"completed": 0, "total": 0}
    factory = get_session_factory()
    async with expand_lock:
        async with factory() as progress_session:
            await update_task_progress(
                progress_session,
                "tmdb_sync",
                status="running",
                phase="正在抓取并解析热门榜单",
            )
            await progress_session.commit()
        async with factory() as session:
            result = await sync_hot_targets(session, settings, client)
            top250 = await sync_top250_targets(session, settings, client)
            anime = await sync_anime_targets(session, settings, client)
            source = (
                "douban_hot"
                if settings.trending_source == "douban"
                else "tmdb_trending"
            )
            await session.commit()

        async with factory() as progress_session:
            await update_task_progress(
                progress_session,
                "tmdb_sync",
                status="running",
                phase=(
                    "榜单解析完成，正在重建精选目录"
                    f"（热门 {result.resolved} 条，Top250 {top250.resolved} 条，"
                    f"动漫 {anime.resolved} 条）"
                ),
                completed=result.resolved + top250.resolved + anime.resolved,
                total=result.fetched + top250.fetched + anime.fetched,
            )
            await progress_session.commit()

        async with factory() as session:
            hot_item_ids = set(
                (
                    await session.execute(
                        select(CatalogTarget.matched_media_item_id).where(
                            CatalogTarget.source == source,
                            CatalogTarget.status == CatalogTargetStatus.matched,
                            CatalogTarget.matched_media_item_id.is_not(None),
                        )
                    )
                ).scalars()
            )
            top250_item_ids = set(
                (
                    await session.execute(
                        select(CatalogTarget.matched_media_item_id).where(
                            CatalogTarget.collection_ranks.contains(
                                '"douban_top250":'
                            ),
                            CatalogTarget.status == CatalogTargetStatus.matched,
                            CatalogTarget.matched_media_item_id.is_not(None),
                        )
                    )
                ).scalars()
            )
            generated = await CatalogGenerator(session, settings).generate_all(
                item_ids=hot_item_ids | top250_item_ids,
                cleanup_hot=True,
                fetch_episode_metadata=False,
            )
            await session.commit()
    async with factory() as progress_session:
        await update_task_progress(
            progress_session,
            "tmdb_sync",
            status="running",
            phase="精选目录已重建，正在刷新媒体库",
            completed=result.fetched + top250.fetched + anime.fetched,
            total=result.fetched + top250.fetched + anime.fetched,
        )
        await progress_session.commit()
    emby = EmbyClient(settings)
    anime_library = await emby.sync_anime_library_path()
    refresh = await emby.notify_media_updated(
        generated.paths
        + [
            "STRM/豆瓣热门电影",
            "STRM/豆瓣热门剧集",
            "STRM/豆瓣电影Top250",
        ]
    )
    if (
        result.created
        or result.reprioritized
        or top250.created
        or top250.reprioritized
        or anime.created
        or anime.reprioritized
    ):
        async with factory() as wake_session:
            await request_task_run(wake_session, "catalog_supplement")
            await add_event(
                wake_session,
                level="info",
                module="worker",
                event_type="task.triggered",
                task_key="catalog_supplement",
                message="热门影视与动漫候选同步已触发资源补库",
            )
            await wake_session.commit()
    return {
        "completed": result.fetched + top250.fetched + anime.fetched,
        "total": result.fetched + top250.fetched + anime.fetched,
        "success": (
            result.created
            + result.reprioritized
            + top250.created
            + top250.reprioritized
            + anime.created
            + anime.reprioritized
        ),
        "resolved": result.resolved + top250.resolved + anime.resolved,
        "created": result.created + top250.created + anime.created,
        "reprioritized": result.reprioritized + top250.reprioritized + anime.reprioritized,
        "already_matched": (
            result.already_matched + top250.already_matched + anime.already_matched
        ),
        "source": settings.trending_source,
        "hot_items": len(hot_item_ids),
        "top250_items": len(top250_item_ids),
        "anime": {
            "seasonal": anime.seasonal,
            "classic_global": anime.classic_global,
            "classic_cn": anime.classic_cn,
            "migration_dry_run": anime.legacy_migration,
            "migration_report": anime.migration_report,
        },
        "generated": generated.strm_files,
        "removed": generated.removed,
        "refresh": refresh,
        "anime_library": anime_library,
    }


async def op_search_index() -> dict:
    settings = await _settings()
    factory = get_session_factory()
    async with factory() as channel_session:
        try:
            await sync_pansou_if_due(channel_session)
            await channel_session.commit()
        except Exception:  # noqa: BLE001
            await channel_session.commit()
            logger.exception("PanSou channel synchronization failed; using stored channels")
        channels = await enabled_search_channels(channel_session)
    client = IndependentSearchClient(settings, channels=channels)
    if not client.configured:
        return {"completed": 0, "total": 0}
    if search_index_lock.locked() or expand_lock.locked():
        return {"completed": 0, "total": 0}
    async with search_index_lock, expand_lock:
        async with factory() as session:
            seen, inserted = await prefetch_search_index(session, settings, client)
            await session.commit()
            return {"completed": seen, "total": seen, "success": inserted}


async def op_supplement() -> dict:
    settings = await _settings()
    factory = get_session_factory()
    async with factory() as channel_session:
        channels = await enabled_search_channels(channel_session)
    search_client = IndependentSearchClient(settings, channels=channels)
    tmdb = TMDBClient(settings)
    adapter = get_quark_adapter(settings)
    if not isinstance(adapter, DirectQuarkAdapter):
        return {"completed": 0, "total": 0}
    if expand_lock.locked():
        return {"completed": 0, "total": 0}
    now = datetime.now(timezone.utc)
    async with factory() as counter_session:
        ready_total = int((await counter_session.execute(
            select(func.count()).select_from(CatalogTarget).where(
                CatalogTarget.status.in_([CatalogTargetStatus.pending, CatalogTargetStatus.not_found]),
                or_(CatalogTarget.next_search_at.is_(None), CatalogTarget.next_search_at <= now),
            )
        )).scalar() or 0)
        queue_total = int((await counter_session.execute(
            select(func.count()).select_from(CatalogTarget).where(
                CatalogTarget.status.in_([CatalogTargetStatus.pending, CatalogTargetStatus.not_found])
            )
        )).scalar() or 0)
        unresolved_share_total = int((await counter_session.execute(
            select(func.count()).select_from(MediaSource).where(
                MediaSource.provider == "quark",
                MediaSource.status != SourceStatus.invalid,
                MediaSource.share_url.is_not(None),
                or_(
                    MediaSource.share_file_id.is_(None),
                    MediaSource.share_file_id == "",
                ),
            )
        )).scalar() or 0)

    search_enabled = search_client.configured and tmdb.configured
    planned_search_total = (
        min(ready_total, max(1, settings.catalog_supplement_batch_size))
        if search_enabled else 0
    )
    current_batch_total = planned_search_total
    expansion_attempted = 0

    async def expansion_progress(done: int, expansion_total: int) -> None:
        nonlocal current_batch_total
        current_batch_total = expansion_total + planned_search_total
        async with factory() as progress_session:
            await update_task_progress(
                progress_session, "catalog_supplement", status="running",
                phase=f"正在展开历史分享 {done}/{expansion_total}",
                completed=done,
                total=current_batch_total,
            )
            await progress_session.commit()

    async def progress(done: int, batch_total: int) -> None:
        nonlocal current_batch_total
        current_batch_total = expansion_attempted + batch_total
        async with factory() as progress_session:
            await update_task_progress(
                progress_session, "catalog_supplement", status="running",
                phase=f"正在验证本批资源 {done}/{batch_total}",
                completed=expansion_attempted + done,
                total=current_batch_total,
            )
            await progress_session.commit()

    async with expand_lock:
        async with factory() as session:
            expanded = await expand_quark_shares(
                session,
                adapter,
                limit=max(
                    1,
                    settings.quark_expand_batch_size,
                    settings.catalog_supplement_batch_size,
                ),
                concurrency=max(1, settings.catalog_supplement_target_concurrency),
                failure_registry=FailureRegistry(settings),
                progress_callback=expansion_progress,
            )
            expansion_attempted = expanded.items_scanned
            result = None
            if search_enabled:
                quark = DirectQuarkAdapter(settings, authenticated=False)
                try:
                    result = await supplement_catalog(
                        session, settings, search_client,
                        quark, tmdb,
                        limit=max(1, settings.catalog_supplement_batch_size),
                        progress_callback=progress,
                    )
                finally:
                    await quark.aclose()
            matched = result.matched if result else 0
            # Publish catalog matches before the full filesystem generation pass.
            # Generation can take minutes on large libraries and must not keep the
            # whole supplement batch invisible in an open transaction.
            await session.commit()
            affected_item_ids = expanded.item_ids | (
                result.media_item_ids if result else set()
            )
            if affected_item_ids:
                async with factory() as progress_session:
                    await update_task_progress(
                        progress_session, "catalog_supplement", status="running",
                        phase="正在生成媒体目录",
                        completed=current_batch_total,
                        total=current_batch_total,
                    )
                    await progress_session.commit()
                generated = await CatalogGenerator(session, settings).generate_all(
                    item_ids=affected_item_ids
                )
                async with factory() as progress_session:
                    await update_task_progress(
                        progress_session, "catalog_supplement", status="running",
                        phase="正在提交本批结果",
                        completed=current_batch_total,
                        total=current_batch_total,
                    )
                    await progress_session.commit()
                await session.commit()
            if affected_item_ids:
                await EmbyClient(settings).notify_media_updated(generated.paths)
            target_processed = (
                result.matched + result.not_found + result.skipped if result else 0
            )
            processed = expansion_attempted + target_processed
            work_progressed = expanded.items_expanded + target_processed
            search_errors = result.errors if result else []
            ready_remaining = max(0, ready_total - target_processed)
            waiting_retry = max(0, queue_total - ready_total - matched)
            return {
                "completed": processed,
                "total": processed + ready_remaining,
                "queue_remaining": ready_remaining,
                "waiting_retry": waiting_retry,
                "ready_at_start": ready_total,
                "success": expanded.items_expanded + matched,
                "work_progressed": work_progressed,
                "failed": len(expanded.errors) + len(search_errors),
                "not_found": result.not_found if result else 0,
                "shares_scanned": expanded.items_scanned,
                "shares_expanded": expanded.items_expanded,
                "share_files_created": expanded.files_created,
            }


async def op_catalog_metadata() -> dict:
    settings = await _settings()
    tmdb = TMDBClient(settings)
    if not tmdb.configured:
        raise RuntimeError("TMDB credentials are not configured")
    factory = get_session_factory()
    async with factory() as count_session:
        item_ids = list(
            (
                await count_session.execute(
                    select(MediaItem.id)
                    .where(
                        MediaItem.tmdb_id.is_not(None),
                        or_(
                            MediaItem.extra_meta.is_(None),
                            ~MediaItem.extra_meta.contains(
                                f'"metadata_schema_version":{FULL_METADATA_VERSION}'
                            ),
                            func.coalesce(func.trim(MediaItem.overview), "") == "",
                            (
                                MediaItem.media_type.in_(
                                    [MediaType.tv, MediaType.anime]
                                )
                                & ~MediaItem.extra_meta.contains('"series_status":"Ended"')
                                & ~MediaItem.extra_meta.contains('"series_status":"Canceled"')
                            ),
                        ),
                    )
                    .order_by(MediaItem.id)
                )
            ).scalars()
        )
    hydrated = 0
    incomplete = 0
    errors: list[str] = []
    batch_size = 100
    for offset in range(0, len(item_ids), batch_size):
        batch_ids = item_ids[offset : offset + batch_size]
        async with factory() as session:
            items = list(
                (
                    await session.execute(
                        select(MediaItem)
                        .where(MediaItem.id.in_(batch_ids))
                        .options(
                            selectinload(MediaItem.files).selectinload(MediaFile.sources)
                        )
                    )
                ).scalars()
            )
            result = await enrich_metadata_batch(session, tmdb, items)
            await session.commit()
        hydrated += result.hydrated
        incomplete += result.incomplete
        errors.extend(result.errors)
        async with factory() as progress_session:
            await update_task_progress(
                progress_session,
                "catalog_metadata",
                status="running",
                phase=(
                    "正在补齐元数据并校验剧集 "
                    f"{min(offset + batch_size, len(item_ids))}/{len(item_ids)}"
                ),
                completed=min(offset + batch_size, len(item_ids)),
                total=len(item_ids),
            )
            await progress_session.commit()

    async with expand_lock:
        async with factory() as session:
            generated = await CatalogGenerator(session, settings).generate_all(
                item_ids=set(item_ids)
            )
            await session.commit()
    refresh_updates = 0
    refresh_failures = 0
    if generated.paths:
        refresh = await EmbyClient(settings).notify_media_updated(generated.paths)
        refresh_updates += int(refresh.get("updated") or 0)
        refresh_failures += 0 if refresh.get("ok") else 1

    async with factory() as artwork_count_session:
        artwork_item_ids = list(
            (
                await artwork_count_session.execute(
                    select(MediaItem.id)
                    .join(MediaFile, MediaFile.media_item_id == MediaItem.id)
                    .where(
                        MediaItem.status.in_(
                            [ItemStatus.active, ItemStatus.unmatched]
                        ),
                        MediaFile.status.in_(
                            [ItemStatus.active, ItemStatus.unmatched]
                        ),
                        MediaFile.logical_path.is_not(None),
                        or_(
                            MediaItem.poster_path.like("http://%"),
                            MediaItem.poster_path.like("https://%"),
                            MediaItem.backdrop_path.like("http://%"),
                            MediaItem.backdrop_path.like("https://%"),
                        ),
                        or_(
                            MediaItem.extra_meta.is_(None),
                            ~MediaItem.extra_meta.contains(
                                '"artwork_cached":true'
                            ),
                        ),
                    )
                    .distinct()
                    .order_by(MediaItem.id)
                )
            ).scalars()
        )

    artwork_cached = 0
    artwork_failed = 0
    artwork_images = 0
    artwork_batch_size = 100
    total_work = len(item_ids) + len(artwork_item_ids)
    for offset in range(0, len(artwork_item_ids), artwork_batch_size):
        batch_ids = artwork_item_ids[offset : offset + artwork_batch_size]
        async with factory() as session:
            artwork = await CatalogGenerator(session, settings).backfill_artwork(
                set(batch_ids)
            )
            await session.commit()
        artwork_cached += artwork.artwork_items
        artwork_failed += artwork.artwork_failures
        artwork_images += artwork.images
        if artwork.paths:
            refresh = await EmbyClient(settings).notify_media_updated(artwork.paths)
            refresh_updates += int(refresh.get("updated") or 0)
            refresh_failures += 0 if refresh.get("ok") else 1
        async with factory() as progress_session:
            artwork_completed = min(
                offset + artwork_batch_size, len(artwork_item_ids)
            )
            await update_task_progress(
                progress_session,
                "catalog_metadata",
                status="running",
                phase=(
                    "正在缓存本地封面并刷新 Emby "
                    f"{artwork_completed}/{len(artwork_item_ids)}"
                ),
                completed=len(item_ids) + artwork_completed,
                total=total_work,
            )
            await progress_session.commit()

    local_refresh = await EmbyClient(settings).refresh_missing_local_metadata()
    refresh_updates += int(local_refresh.get("updated") or 0)
    refresh_failures += 0 if local_refresh.get("ok") else 1

    return {
        "completed": total_work,
        "total": total_work,
        "success": hydrated + artwork_cached,
        "failed": (
            len(errors)
            + len(generated.errors)
            + artwork_failed
            + refresh_failures
        ),
        "incomplete": incomplete,
        "generation_errors": len(generated.errors),
        "artwork_cached": artwork_cached,
        "artwork_failed": artwork_failed,
        "artwork_images": artwork_images,
        "region_paths": {
            "ok": True,
            "ready": False,
            "message": "deferred until metadata-preserving library migration",
        },
        "refresh": {
            "ok": refresh_failures == 0,
            "updated": refresh_updates,
            "failed_batches": refresh_failures,
            "local_metadata": local_refresh,
        },
    }


async def op_catalog_cleanup() -> dict:
    settings = await _settings()
    factory = get_session_factory()
    async with factory() as repair_session:
        repair_target_ids, unsearchable = await _queue_orphan_repairs(
            repair_session
        )
        await repair_session.commit()
    if repair_target_ids:
        async def publish_repair_progress(_result: dict | None = None) -> None:
            async with factory() as progress_session:
                repair_states = list(
                    (
                        await progress_session.execute(
                            select(CatalogTarget.status).where(
                                CatalogTarget.id.in_(repair_target_ids)
                            )
                        )
                    ).scalars()
                )
                resolved = sum(
                    status in {
                        CatalogTargetStatus.matched,
                        CatalogTargetStatus.not_found,
                    }
                    for status in repair_states
                )
                await update_task_progress(
                    progress_session,
                    "catalog_cleanup",
                    status="running",
                    phase=(
                        f"正在补搜失效资源 {resolved}/{len(repair_target_ids)}"
                    ),
                    completed=resolved,
                    total=len(repair_target_ids) + unsearchable,
                )
                await progress_session.commit()

        await publish_repair_progress()
        await run_catalog_supplement(
            allow_disabled=True,
            after_batch=publish_repair_progress,
        )
        async with factory() as check_session:
            repair_states = list(
                (
                    await check_session.execute(
                        select(CatalogTarget.status).where(
                            CatalogTarget.id.in_(repair_target_ids)
                        )
                    )
                ).scalars()
            )
        unresolved = sum(
            status not in {
                CatalogTargetStatus.matched,
                CatalogTargetStatus.not_found,
            }
            for status in repair_states
        )
        if unresolved:
            return {
                "completed": len(repair_target_ids) - unresolved,
                "total": len(repair_target_ids) + unsearchable,
                "success": 0,
                "failed": 0,
                "repair_queued": len(repair_target_ids),
                "repair_unresolved": unresolved,
                "repair_unsearchable": unsearchable,
                "phase": "补搜未完成，本轮未执行删除",
            }
    async with expand_lock:
        async with factory() as progress_session:
            await update_task_progress(
                progress_session,
                "catalog_cleanup",
                status="running",
                phase="正在扫描全库并清理孤儿路径",
                completed=0,
                total=0,
            )
            await progress_session.commit()
        async with factory() as session:
            result = await CatalogGenerator(session, settings).generate_all()
            await session.commit()
    processed = result.movies + result.shows
    return {
        "completed": processed,
        "total": processed,
        "success": result.removed,
        "failed": len(result.errors),
        "removed": result.removed,
        "strm_files": result.strm_files,
        "repair_queued": len(repair_target_ids),
        "repair_unsearchable": unsearchable,
    }


async def _queue_orphan_repairs(session) -> tuple[set[str], int]:
    """Queue published items with no usable source before deleting their files."""
    available_source = (
        select(MediaSource.id)
        .join(MediaFile, MediaFile.id == MediaSource.media_file_id)
        .where(
            MediaFile.media_item_id == MediaItem.id,
            MediaFile.status.in_([ItemStatus.active, ItemStatus.unmatched]),
            MediaSource.status == SourceStatus.available,
            MediaSource.share_file_id.is_not(None),
            MediaSource.share_file_id != "",
        )
        .exists()
    )
    items = list(
        (
            await session.execute(
                select(MediaItem)
                .join(MediaFile, MediaFile.media_item_id == MediaItem.id)
                .where(
                    MediaItem.status.in_([ItemStatus.active, ItemStatus.unmatched]),
                    MediaFile.logical_path.is_not(None),
                    MediaFile.logical_path != "",
                    ~available_source,
                )
                .distinct()
            )
        ).scalars()
    )
    queued: set[str] = set()
    unsearchable = 0
    now = datetime.now(timezone.utc)
    for item in items:
        if not item.tmdb_id:
            unsearchable += 1
            continue
        target = (
            await session.execute(
                select(CatalogTarget).where(
                    CatalogTarget.media_type == item.media_type,
                    CatalogTarget.tmdb_id == item.tmdb_id,
                )
            )
        ).scalar_one_or_none()
        if target is None:
            target = CatalogTarget(
                source="repair",
                media_type=item.media_type,
                title=item.title,
                year=item.year,
                tmdb_id=item.tmdb_id,
            )
            session.add(target)
            await session.flush()
        target.status = CatalogTargetStatus.pending
        target.next_search_at = now
        target.matched_media_item_id = item.id
        queued.add(target.id)
    await session.flush()
    return queued, unsearchable


async def sync_featured_library_order() -> None:
    """Keep featured libraries ordered without changing their media paths."""
    settings = await _settings()
    client = EmbyClient(settings)
    visibility = await client.exclude_featured_libraries_from_search()
    if not visibility.get("ok"):
        logger.warning(
            "Emby featured search visibility skipped: %s",
            visibility.get("message") or "library information unavailable",
        )
    elif visibility.get("updated"):
        logger.info(
            "Emby featured libraries excluded from global search count=%s",
            visibility["updated"],
        )
    result = await client.order_featured_libraries()
    if result.get("ready"):
        if result.get("updated_users"):
            logger.info(
                "Emby featured libraries ordered users=%s",
                result["updated_users"],
            )
        return
    logger.warning(
        "Emby featured library ordering skipped: %s",
        result.get("message") or "library information unavailable",
    )


async def op_quark_cache_cleanup() -> dict:
    settings = await _settings()
    adapter = get_quark_adapter(settings)
    factory = get_session_factory()
    async with factory() as session:
        await ensure_task_states(session)
        state = await session.get(TaskState, "quark_cache_cleanup")
        assert state is not None
        try:
            config_payload = json.loads(state.task_config or "{}")
        except (TypeError, ValueError):
            config_payload = {}
        config = CacheCleanupConfig(
            mode=config_payload.get("mode", "time"),
            retention_hours=int(config_payload.get("retention_hours", 72)),
            playback_grace_hours=int(
                config_payload.get("playback_grace_hours", 2)
            ),
        )
        config.validate()
        try:
            run_payload = json.loads(state.run_payload or "null")
        except (TypeError, ValueError):
            run_payload = None
        try:
            previous = json.loads(state.result_detail or "{}")
        except (TypeError, ValueError):
            previous = {}
        state.run_payload = None
        await session.commit()

        dry_run = bool(run_payload and run_payload.get("dry_run", True))
        candidate_ids: set[str] | None = None
        if run_payload and not dry_run:
            preview_token = str(run_payload.get("preview_token") or "")
            expires_value = previous.get("preview_expires_at")
            try:
                expires_at = datetime.fromisoformat(str(expires_value))
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                expires_at = datetime.min.replace(tzinfo=timezone.utc)
            if (
                not preview_token
                or preview_token != previous.get("preview_token")
                or expires_at <= datetime.now(timezone.utc)
                or previous.get("_config") != config_payload
            ):
                raise RuntimeError("清理预览已失效，请重新 dry-run")
            candidate_ids = set(previous.get("_candidate_copy_ids") or [])

        redis_client = None
        try:
            import redis.asyncio as redis_async

            redis_client = redis_async.from_url(
                settings.redis_url, decode_responses=True
            )
            await redis_client.ping()
        except Exception:  # noqa: BLE001
            redis_client = None
        try:
            result = await cleanup_quark_cache(
                session,
                adapter,
                cache_root=settings.quark_cache_root,
                config=config,
                dry_run=dry_run,
                candidate_copy_ids=candidate_ids,
                redis=redis_client,
            )
        finally:
            if redis_client is not None:
                await redis_client.aclose()

        stored = result.public_dict()
        if dry_run:
            stored.update(
                {
                    "preview_token": secrets.token_urlsafe(24),
                    "preview_expires_at": (
                        datetime.now(timezone.utc) + timedelta(minutes=30)
                    ).isoformat(),
                    "_candidate_copy_ids": [
                        row.copy_id for row in result.candidate_rows
                    ],
                    "_config": config_payload,
                }
            )
        state.result_detail = json.dumps(
            stored, ensure_ascii=False, separators=(",", ":")
        )
        await session.commit()

    return {
        **result.public_dict(),
        "completed": result.scanned,
        "total": result.scanned,
        "success": result.candidates if dry_run else result.deleted,
        "failed": result.failed,
        "phase": "dry-run 预览完成" if dry_run else "缓存清理完成",
    }


async def op_resource_match_audit() -> dict:
    """Run a manual source/title audit or queue its confirmed repairs."""
    factory = get_session_factory()
    async with factory() as session:
        state = await session.get(TaskState, RESOURCE_MATCH_AUDIT_KEY)
        if state is None:
            await ensure_task_states(session)
            state = await session.get(TaskState, RESOURCE_MATCH_AUDIT_KEY)
        assert state is not None
        try:
            payload = json.loads(state.run_payload or "{}")
        except (TypeError, ValueError):
            payload = {}
        state.run_payload = None
        previous_report = None
        try:
            previous_report = json.loads(state.result_detail or "null")
        except (TypeError, ValueError):
            previous_report = None
        await session.commit()

    mode = payload.get("mode", "scan")
    if mode == "scan":
        async def progress(done: int, total: int) -> None:
            async with factory() as progress_session:
                await update_task_progress(
                    progress_session,
                    RESOURCE_MATCH_AUDIT_KEY,
                    status="running",
                    phase=f"正在审计已匹配资源 {done}/{total}",
                    completed=done,
                    total=total,
                )
                await progress_session.commit()

        async with factory() as session:
            report = await scan_resource_match_audit(session, progress_callback=progress)
            async with factory() as report_session:
                report_state = await report_session.get(TaskState, RESOURCE_MATCH_AUDIT_KEY)
                assert report_state is not None
                report_state.result_detail = json.dumps(
                    report.as_dict(), ensure_ascii=False, separators=(",", ":")
                )
                await report_session.commit()
        return {
            "completed": report.checked,
            "total": report.checked,
            "success": report.suspects,
            "failed": 0,
            "phase": f"扫描完成，发现 {report.suspects} 条疑似错误资源",
        }

    if mode != "repair":
        raise RuntimeError("未知的审计操作")
    if not isinstance(previous_report, dict):
        raise RuntimeError("没有可修复的审计报告，请先运行扫描")
    finding_ids = payload.get("finding_ids")
    if finding_ids is not None and not isinstance(finding_ids, list):
        raise RuntimeError("审计修复条目格式无效")
    async with factory() as session:
        repaired = await repair_resource_match_audit(
            session,
            previous_report,
            finding_ids=[str(value) for value in finding_ids] if finding_ids else None,
        )
        report = dict(previous_report)
        report["repair"] = {
            "requested": repaired.requested,
            "repaired": repaired.repaired,
            "skipped": repaired.skipped,
            "errors": repaired.errors,
            "queued_target_ids": repaired.queued_target_ids,
        }
        report_state = await session.get(TaskState, RESOURCE_MATCH_AUDIT_KEY)
        assert report_state is not None
        report_state.result_detail = json.dumps(
            report, ensure_ascii=False, separators=(",", ":")
        )
        await session.commit()
    return {
        "completed": repaired.requested,
        "total": repaired.requested,
        "success": repaired.repaired,
        "failed": len(repaired.errors),
        "phase": (
            f"已重新入队 {repaired.repaired} 条，等待资源补库"
            if repaired.repaired
            else "没有需要重新入队的资源"
        ),
    }


OPERATIONS: dict[str, Operation] = {
    "catalog_supplement": op_supplement,
    "catalog_metadata": op_catalog_metadata,
    "catalog_cleanup": op_catalog_cleanup,
    "search_index_prefetch": op_search_index,
    "tmdb_sync": op_tmdb_sync,
    "quark_cache_cleanup": op_quark_cache_cleanup,
    RESOURCE_MATCH_AUDIT_KEY: op_resource_match_audit,
}


async def _catalog_work_remaining_in_session(
    session,
    *,
    now: datetime | None = None,
) -> bool:
    current = now or datetime.now(timezone.utc)
    target_count = int(
        (
            await session.execute(
                select(func.count()).select_from(CatalogTarget).where(
                    CatalogTarget.status.in_(
                        [
                            CatalogTargetStatus.pending,
                            CatalogTargetStatus.not_found,
                        ]
                    ),
                    or_(
                        CatalogTarget.next_search_at.is_(None),
                        CatalogTarget.next_search_at <= current,
                    ),
                )
            )
        ).scalar()
        or 0
    )
    unresolved_share_count = int(
        (
            await session.execute(
                select(func.count()).select_from(MediaSource).where(
                    MediaSource.provider == "quark",
                    MediaSource.status != SourceStatus.invalid,
                    MediaSource.share_url.is_not(None),
                    or_(
                        MediaSource.share_file_id.is_(None),
                        MediaSource.share_file_id == "",
                    ),
                )
            )
        ).scalar()
        or 0
    )
    return target_count > 0 or unresolved_share_count > 0


async def _catalog_work_remaining() -> bool:
    factory = get_session_factory()
    async with factory() as session:
        return await _catalog_work_remaining_in_session(session)


async def reset_catalog_supplement_idle_schedule(
    *,
    now: datetime | None = None,
    recheck_work: bool = False,
) -> datetime | None:
    """Anchor the next idle check to the time the drain actually finished."""
    factory = get_session_factory()
    async with factory() as session:
        await ensure_task_states(session)
        state = (
            await session.execute(
                select(TaskState)
                .where(TaskState.key == "catalog_supplement")
                .with_for_update()
            )
        ).scalar_one()
        assert state is not None
        if state.paused:
            state.next_run_at = None
        else:
            finished_at = now or datetime.now(timezone.utc)
            if finished_at.tzinfo is None:
                finished_at = finished_at.replace(tzinfo=timezone.utc)
            if recheck_work and await _catalog_work_remaining_in_session(
                session,
                now=finished_at,
            ):
                state.next_run_at = finished_at
            else:
                state.next_run_at = task_next_run_at(
                    state,
                    now=finished_at,
                )
        next_run_at = state.next_run_at
        await session.commit()
    return next_run_at


async def run_catalog_supplement(
    *,
    allow_disabled: bool = False,
    after_batch: Callable[[dict], Awaitable[None]] | None = None,
) -> dict:
    """Drain productive supplement batches, then return to the idle schedule."""
    if supplement_drain_lock.locked():
        return {"skipped": True}
    async with supplement_drain_lock:
        return await _drain_catalog_supplement(
            allow_disabled=allow_disabled,
            after_batch=after_batch,
        )


async def _drain_catalog_supplement(
    *,
    allow_disabled: bool = False,
    after_batch: Callable[[dict], Awaitable[None]] | None = None,
) -> dict:
    first_batch = True
    result: dict = {"completed": 0, "total": 0}
    while True:
        if (
            not first_batch
            and not allow_disabled
            and await _task_paused("catalog_supplement")
        ):
            return result
        result = await run_monitored(
            "catalog_supplement",
            op_supplement,
            allow_disabled=allow_disabled,
        )
        if result.get("skipped"):
            return result
        if after_batch is not None:
            await after_batch(result)
        if int(result.get("work_progressed", 0)) <= 0:
            await reset_catalog_supplement_idle_schedule()
            return result
        if not await _catalog_work_remaining():
            await reset_catalog_supplement_idle_schedule(
                recheck_work=True,
            )
            return result
        first_batch = False
        await asyncio.sleep(0)


async def execute_task(key: str, *, allow_disabled: bool = False) -> dict:
    if key == "catalog_supplement":
        return await run_catalog_supplement(allow_disabled=allow_disabled)
    return await run_monitored(
        key,
        OPERATIONS[key],
        allow_disabled=allow_disabled,
    )


async def control_loop() -> None:
    while True:
        factory = get_session_factory()
        async with factory() as session:
            await ensure_task_states(session)
            rows = (
                await session.execute(
                    select(TaskState).where(TaskState.run_requested.is_(True))
                )
            ).scalars().all()
            keys = [row.key for row in rows if row.key not in running_tasks]
            stop_rows = (
                await session.execute(
                    select(TaskState).where(TaskState.cancel_requested.is_(True))
                )
            ).scalars().all()
            for row in stop_rows:
                handle = running_task_handles.get(row.key)
                if handle is not None and not handle.done():
                    handle.cancel()
                elif row.key not in running_tasks:
                    row.status = "idle"
                    row.phase = "已停止"
                    row.cancel_requested = False
                    row.run_requested = False
                    row.retry_requested = False
            await session.commit()
        for key in keys:
            if key in OPERATIONS:
                asyncio.create_task(execute_task(key, allow_disabled=True))
        # 手动运行/停止的领取延迟直接决定控制台的响应体感；
        # 查询只扫 6 行 TaskState，1 秒轮询开销可忽略。
        await asyncio.sleep(1)


def task_schedule_fingerprint(state: TaskState) -> tuple:
    return (
        not state.paused,
        state.schedule_type,
        state.schedule_start_at,
        state.cron_expression,
    )


def _utc_timestamp(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def reconcile_task_schedules(
    scheduler: AsyncIOScheduler,
    fingerprints: dict[str, tuple],
    published_next_runs: dict[str, datetime | None],
) -> None:
    factory = get_session_factory()
    async with factory() as session:
        await ensure_task_states(session)
        states = {
            state.key: state
            for state in (
                await session.execute(
                    select(TaskState).where(TaskState.key.in_(TASK_DEFINITIONS))
                )
            ).scalars()
        }
        for key in TASK_DEFINITIONS:
            state = states[key]
            fingerprint = task_schedule_fingerprint(state)
            stored_next = _utc_timestamp(state.next_run_at)
            job = scheduler.get_job(key)
            if state.paused:
                if job is not None:
                    scheduler.remove_job(key)
                state.next_run_at = None
                fingerprints[key] = fingerprint
                published_next_runs[key] = None
                continue

            schedule_changed = fingerprints.get(key) != fingerprint
            if job is None or schedule_changed:
                scheduler.add_job(
                    run_scheduled,
                    trigger=task_trigger(state),
                    args=[key],
                    id=key,
                    replace_existing=True,
                    max_instances=1,
                    coalesce=True,
                )
                job = scheduler.get_job(key)
            if job is not None:
                published_next = _utc_timestamp(published_next_runs.get(key))
                job_next = _utc_timestamp(job.next_run_time)
                first_reconcile_wake = (
                    key not in published_next_runs
                    and stored_next is not None
                    and job_next is not None
                    and stored_next < job_next
                )
                external_override = (
                    key in published_next_runs
                    and stored_next is not None
                    and stored_next != published_next
                )
                if (
                    (first_reconcile_wake or external_override)
                    and job_next is not None
                    and stored_next != job_next
                ):
                    immediate_or_stored = max(
                        stored_next,
                        datetime.now(timezone.utc),
                    )
                    scheduler.modify_job(
                        key,
                        next_run_time=immediate_or_stored,
                    )
                    job = scheduler.get_job(key)

            fingerprints[key] = fingerprint
            next_run = _utc_timestamp(job.next_run_time)
            state.next_run_at = next_run
            published_next_runs[key] = next_run
        await session.commit()


async def schedule_monitor(scheduler: AsyncIOScheduler) -> None:
    """Reconcile persisted schedules and publish accurate next-run times."""
    fingerprints: dict[str, tuple] = {}
    published_next_runs: dict[str, datetime | None] = {}
    while True:
        await reconcile_task_schedules(
            scheduler,
            fingerprints,
            published_next_runs,
        )
        await asyncio.sleep(5)


async def heartbeat() -> None:
    logger.info("worker heartbeat media_library=%s", base_settings.media_library_path)


async def cleanup() -> None:
    factory = get_session_factory()
    async with factory() as session:
        await prune_events(session)
        await session.commit()


async def directed_search_loop() -> None:
    """Drain user-created searches without exposing another scheduled task."""
    factory = get_session_factory()
    while True:
        try:
            async with factory() as session:
                await expire_directed_jobs(session)
                job_id = (await session.execute(select(DirectedSearchJob.id).where(DirectedSearchJob.status == DirectedSearchJobStatus.queued).order_by(DirectedSearchJob.created_at).limit(1))).scalar_one_or_none()
                await session.commit()
            if job_id and not directed_search_lock.locked():
                async with directed_search_lock:
                    try:
                        await asyncio.wait_for(run_directed_search_job(job_id, await _settings()), timeout=180)
                    except asyncio.TimeoutError:
                        async with factory() as session:
                            job = await session.get(DirectedSearchJob, job_id)
                            if job and job.status == DirectedSearchJobStatus.running:
                                job.status = DirectedSearchJobStatus.failed
                                job.phase = "搜索超时"
                                job.error = "搜索超过 3 分钟，已安全停止"
                                await session.commit()
                    except Exception as exc:  # noqa: BLE001
                        logger.exception("directed search failed id=%s", job_id)
                        async with factory() as session:
                            job = await session.get(DirectedSearchJob, job_id)
                            if job and job.status not in {DirectedSearchJobStatus.cancelled, DirectedSearchJobStatus.expired}:
                                job.status = DirectedSearchJobStatus.failed
                                job.phase = "搜索失败"
                                job.error = _directed_search_error(exc)
                                await session.commit()
        except Exception:  # noqa: BLE001
            logger.exception("directed search polling failed")
        await asyncio.sleep(2)


async def run_scheduled(key: str) -> None:
    await execute_task(key)


async def main() -> None:
    base_settings.media_library_path.mkdir(parents=True, exist_ok=True)
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        await ensure_task_states(session)
        interrupted = await recover_interrupted_tasks(session)
        await session.commit()
    if interrupted:
        logger.warning("Recovered interrupted task states count=%s", interrupted)
    scheduler = AsyncIOScheduler(timezone=TASK_TIMEZONE)
    scheduler.add_job(heartbeat, "interval", minutes=5, id="heartbeat")
    scheduler.add_job(
        sync_featured_library_order,
        "interval",
        minutes=5,
        id="featured_library_order",
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(cleanup, "interval", hours=6, id="cleanup")
    scheduler.start()
    logger.info("StreamWeave worker started")
    await asyncio.gather(control_loop(), schedule_monitor(scheduler), directed_search_loop())


if __name__ == "__main__":
    asyncio.run(main())
