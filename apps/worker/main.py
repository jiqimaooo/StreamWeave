"""Background worker with persistent progress and runtime controls."""

from __future__ import annotations

import asyncio
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Awaitable, Callable

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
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
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
    TaskState,
)
from internal.discovery.hot_targets import sync_hot_targets, sync_top250_targets
from internal.discovery.metadata_enrichment import enrich_metadata_batch
from internal.discovery.supplement import IndependentSearchClient, prefetch_search_index, supplement_catalog
from internal.discovery.search_sources import enabled_search_channels, sync_pansou_if_due
from internal.discovery.tmdb import TMDBClient
from internal.emby.client import EmbyClient
from internal.failures.registry import FailureRegistry
from internal.generator.catalog_generator import CatalogGenerator
from internal.monitoring import (
    add_event,
    ensure_task_states,
    prune_events,
    recover_interrupted_tasks,
    update_task_progress,
)

setup_logging()
logger = get_logger("worker")
base_settings = get_settings()
expand_lock = asyncio.Lock()
search_index_lock = asyncio.Lock()
running_tasks: set[str] = set()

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


async def run_monitored(key: str, operation: Operation) -> dict:
    if key in running_tasks or await _task_paused(key):
        return {"skipped": True}
    running_tasks.add(key)
    started = time.monotonic()
    factory = get_session_factory()
    try:
        async with factory() as session:
            state = await session.get(TaskState, key)
            if state is None:
                await ensure_task_states(session)
                state = await session.get(TaskState, key)
            assert state is not None
            state.status = "running"
            state.phase = "正在启动"
            state.completed = 0
            state.total = 0
            state.last_started_at = datetime.now(timezone.utc)
            state.last_error = None
            state.run_requested = False
            state.retry_requested = False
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
                session, key, status="success", phase="已完成",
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
                    f"（热门 {result.resolved} 条，Top250 {top250.resolved} 条）"
                ),
                completed=result.resolved + top250.resolved,
                total=result.fetched + top250.fetched,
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
            completed=result.fetched + top250.fetched,
            total=result.fetched + top250.fetched,
        )
        await progress_session.commit()
    refresh = await EmbyClient(settings).notify_media_updated(
        generated.paths
        + [
            "STRM/豆瓣热门电影",
            "STRM/豆瓣热门剧集",
            "STRM/豆瓣电影Top250",
        ]
    )
    return {
        "completed": result.fetched + top250.fetched,
        "total": result.fetched + top250.fetched,
        "success": (
            result.created
            + result.reprioritized
            + top250.created
            + top250.reprioritized
        ),
        "resolved": result.resolved + top250.resolved,
        "created": result.created + top250.created,
        "reprioritized": result.reprioritized + top250.reprioritized,
        "already_matched": result.already_matched + top250.already_matched,
        "source": settings.trending_source,
        "hot_items": len(hot_item_ids),
        "top250_items": len(top250_item_ids),
        "generated": generated.strm_files,
        "removed": generated.removed,
        "refresh": refresh,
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
    if not settings.search_index_prefetch_enabled or not client.configured:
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
            if expanded.items_expanded or matched:
                affected_item_ids = expanded.item_ids | (
                    result.media_item_ids if result else set()
                )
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
            if expanded.items_expanded or matched:
                await EmbyClient(settings).notify_media_updated(generated.paths)
            target_processed = (
                result.matched + result.not_found + result.skipped if result else 0
            )
            processed = expansion_attempted + target_processed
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
                            ~MediaItem.extra_meta.contains('"metadata_hydrated":true'),
                            func.coalesce(func.trim(MediaItem.overview), "") == "",
                            (
                                (MediaItem.media_type == MediaType.tv)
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
    }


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


OPERATIONS: dict[str, Operation] = {
    "catalog_supplement": op_supplement,
    "catalog_metadata": op_catalog_metadata,
    "catalog_cleanup": op_catalog_cleanup,
    "search_index_prefetch": op_search_index,
    "tmdb_sync": op_tmdb_sync,
}


async def control_loop() -> None:
    while True:
        factory = get_session_factory()
        async with factory() as session:
            await ensure_task_states(session)
            rows = (await session.execute(select(TaskState).where(TaskState.run_requested.is_(True), TaskState.paused.is_(False)))).scalars().all()
            keys = [row.key for row in rows if row.key not in running_tasks]
            await session.commit()
        for key in keys:
            operation = OPERATIONS.get(key)
            if operation:
                asyncio.create_task(run_monitored(key, operation))
        await asyncio.sleep(5)


async def schedule_monitor(scheduler: AsyncIOScheduler) -> None:
    """Apply interval changes and publish the next scheduled run within five seconds."""
    while True:
        settings = await _settings()
        desired = {
            "tmdb_sync": max(3600, settings.tmdb_sync_interval_hours * 3600),
            "search_index_prefetch": max(60, settings.search_index_prefetch_interval_minutes * 60),
            "catalog_cleanup": 24 * 3600,
            "catalog_metadata": 24 * 3600,
        }
        for key, seconds in desired.items():
            job = scheduler.get_job(key)
            current = getattr(getattr(job, "trigger", None), "interval", None)
            if job and current and int(current.total_seconds()) != seconds:
                scheduler.reschedule_job(key, trigger="interval", seconds=seconds)
        factory = get_session_factory()
        async with factory() as session:
            for key in desired:
                state = await session.get(TaskState, key)
                job = scheduler.get_job(key)
                if state and job:
                    state.next_run_at = job.next_run_time
            await session.commit()
        await asyncio.sleep(5)


async def supplement_forever() -> None:
    while True:
        result = await run_monitored("catalog_supplement", op_supplement)
        delay = 1 if result.get("completed") else 60
        factory = get_session_factory()
        async with factory() as session:
            state = await session.get(TaskState, "catalog_supplement")
            if state:
                state.next_run_at = datetime.now(timezone.utc) + timedelta(seconds=delay)

            # Exit when all targets have been processed (matched + not_found = total)
            status_rows = (await session.execute(
                select(CatalogTarget.status, func.count()).group_by(CatalogTarget.status)
            )).all()
            counts = {s.value: int(c) for s, c in status_rows}
            total = sum(counts.values())
            processed = counts.get("matched", 0) + counts.get("not_found", 0)
            await session.commit()

        if processed >= total and total > 0:
            async with factory() as session:
                state2 = await session.get(TaskState, "catalog_supplement")
                if state2:
                    state2.phase = "全量处理完成，等待新目标"
                    state2.status = "success"
                await session.commit()
            delay = 3600  # 全量完成后每小时检查一次是否有新目标
        await asyncio.sleep(delay)


async def heartbeat() -> None:
    logger.info("worker heartbeat media_library=%s", base_settings.media_library_path)


async def cleanup() -> None:
    factory = get_session_factory()
    async with factory() as session:
        await prune_events(session)
        await session.commit()


async def run_scheduled(key: str) -> None:
    await run_monitored(key, OPERATIONS[key])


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
    scheduler = AsyncIOScheduler()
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
    scheduler.add_job(run_scheduled, CronTrigger(hour=6, minute=0), args=["tmdb_sync"], id="tmdb_sync")
    scheduler.add_job(run_scheduled, "interval", args=["search_index_prefetch"], minutes=max(1, base_settings.search_index_prefetch_interval_minutes), id="search_index_prefetch")
    scheduler.add_job(run_scheduled, "interval", args=["catalog_cleanup"], hours=24, id="catalog_cleanup")
    scheduler.add_job(run_scheduled, CronTrigger(hour=4, minute=0), args=["catalog_metadata"], id="catalog_metadata")
    scheduler.start()
    logger.info("StreamWeave worker started")
    await asyncio.gather(control_loop(), schedule_monitor(scheduler), supplement_forever())


if __name__ == "__main__":
    asyncio.run(main())
