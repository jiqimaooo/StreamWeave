"""Background worker with persistent progress and runtime controls."""

from __future__ import annotations

import asyncio
import json
import secrets
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Awaitable, Callable

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import selectinload

from adapters.quark.direct import DirectQuarkAdapter
from adapters.quark.factory import get_quark_adapter
from internal.catalog.quark_expand import ExpandResult, expand_quark_shares
from internal.common.logging import get_logger, redact_text, setup_logging
from internal.config.runtime import get_effective_settings
from internal.config.settings import get_settings, warn_unknown_env_keys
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
    PlaybackRepairJob,
    WatchlistEntry,
)
from internal.discovery.hot_targets import (
    HotTargetSyncResult,
    sync_hot_targets,
    sync_top250_targets,
    sync_variety_targets,
)
from internal.discovery.directed_search import expire_directed_jobs, run_directed_search_job
from internal.discovery.anilist import AnimeSyncResult, sync_anime_targets
from internal.discovery.metadata_enrichment import enrich_metadata_batch
from internal.discovery.resource_audit import (
    RESOURCE_MATCH_AUDIT_KEY,
    repair_resource_match_audit,
    scan_resource_match_audit,
)
from internal.discovery.supplement import IndependentSearchClient, prefetch_search_index, supplement_catalog
from internal.discovery.search_sources import (
    enabled_search_channels,
    get_search_source_config,
    sync_pansou_if_due,
)
from internal.discovery.tmdb import FULL_METADATA_VERSION, TMDBClient
from internal.emby.client import EmbyClient
from internal.failures.registry import FailureRegistry
from internal.generator.catalog_generator import CatalogGenerator, GenerateResult
from internal.monitoring import (
    TASK_DEFINITIONS,
    SCHEDULED_TASK_KEYS,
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
from internal.task_execution import current_task_owner
from internal.transfer.cache_cleanup import (
    CacheCleanupConfig,
    cleanup_quark_cache,
)

setup_logging()
logger = get_logger("worker")
base_settings = get_settings()
from internal.catalog.coordination import CatalogWorkLock

expand_lock = CatalogWorkLock()
search_index_lock = asyncio.Lock()
supplement_drain_lock = asyncio.Lock()
running_tasks: set[str] = set()
running_task_handles: dict[str, asyncio.Task] = {}
background_tasks: set[asyncio.Task] = set()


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
    request_only: bool = False,
) -> dict:
    from internal.task_execution import execute_monitored

    return await execute_monitored(
        key, operation, running=running_tasks, handles=running_task_handles,
        allow_disabled=allow_disabled, request_only=request_only,
    )


async def op_tmdb_sync(*, trigger_supplement: bool = True, publish: bool = True) -> dict:
    settings = await _settings()
    client = TMDBClient(settings)
    if not client.configured:
        return {"status": "skipped", "skipped": True, "phase": "未配置 TMDB，无法同步媒体信息"}
    factory = get_session_factory()
    async with factory() as progress_session:
        await update_task_progress(
            progress_session,
            "tmdb_sync",
            status="running",
            phase="正在抓取并解析热门榜单",
        )
        await progress_session.commit()
    source_failures = []

    async def sync_source(operation, default):
        async with factory() as session:
            try:
                result = await operation(session, settings, client)
                await session.commit()
                return result
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await session.rollback()
                source_failures.append(f"{operation.__name__}: {type(exc).__name__}: {exc}")
                logger.exception("target source synchronization failed source=%s", operation.__name__)
                return default

    result = await sync_source(sync_hot_targets, HotTargetSyncResult())
    top250 = await sync_source(sync_top250_targets, HotTargetSyncResult())
    variety = await sync_source(sync_variety_targets, HotTargetSyncResult())
    anime = await sync_source(sync_anime_targets, AnimeSyncResult())
    if len(source_failures) == 4:
        return {"status": "failed", "failed": 4, "phase": "所有榜单来源均同步失败", "errors": source_failures}
    source = "douban_hot" if settings.trending_source == "douban" else "tmdb_trending"

    async with factory() as progress_session:
        await update_task_progress(
            progress_session,
            "tmdb_sync",
            status="running",
            phase=(
                "榜单解析完成，正在重建精选目录"
                f"（热门 {result.resolved} 条，Top250 {top250.resolved} 条，"
                f"综艺 {variety.resolved} 条，动漫 {anime.resolved} 条）"
            ),
            completed=result.resolved + top250.resolved + variety.resolved + anime.resolved,
            total=result.fetched + top250.fetched + variety.fetched + anime.fetched,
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
        variety_item_ids = set(
            (
                await session.execute(
                    select(CatalogTarget.matched_media_item_id).where(
                        CatalogTarget.collection_ranks.contains(
                            '"douban_variety":'
                        ),
                        CatalogTarget.status == CatalogTargetStatus.matched,
                        CatalogTarget.matched_media_item_id.is_not(None),
                    )
                )
            ).scalars()
        )
        if publish:
            async with expand_lock:
                generated = await CatalogGenerator(session, settings).generate_all(
                    item_ids=hot_item_ids | top250_item_ids | variety_item_ids,
                    cleanup_hot=True,
                    fetch_episode_metadata=False,
                )
                await session.commit()
        else:
            generated = GenerateResult()
    refresh = {"ok": True}
    anime_library = {"ok": True}
    variety_library = {"ok": True}
    if publish:
        async with factory() as progress_session:
            await update_task_progress(
                progress_session,
                "tmdb_sync",
                status="running",
                phase="精选目录已重建，正在刷新媒体库",
                completed=result.fetched + top250.fetched + variety.fetched + anime.fetched,
                total=result.fetched + top250.fetched + variety.fetched + anime.fetched,
            )
            await progress_session.commit()
        emby = EmbyClient(settings)
        if emby.enabled:
            anime_library = await emby.sync_anime_library_path()
            if hasattr(emby, "sync_variety_library_paths"):
                variety_library = await emby.sync_variety_library_paths()
            refresh = await emby.notify_media_updated(
                generated.paths
                + [
                    "STRM/豆瓣热门电影",
                    "STRM/豆瓣热门剧集",
                    "STRM/豆瓣热门综艺",
                ]
            )
    if trigger_supplement and (
        result.created
        or result.reprioritized
        or top250.created
        or top250.reprioritized
        or variety.created
        or variety.reprioritized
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
                message="热门影视、综艺与动漫候选同步已触发资源补库",
            )
            await wake_session.commit()
    return {
        "completed": result.fetched + top250.fetched + variety.fetched + anime.fetched,
        "total": result.fetched + top250.fetched + variety.fetched + anime.fetched,
        "success": (
            result.created
            + result.reprioritized
            + top250.created
            + top250.reprioritized
            + variety.created
            + variety.reprioritized
            + anime.created
            + anime.reprioritized
        ),
        "resolved": result.resolved + top250.resolved + variety.resolved + anime.resolved,
        "created": result.created + top250.created + variety.created + anime.created,
        "reprioritized": result.reprioritized + top250.reprioritized + variety.reprioritized + anime.reprioritized,
        "already_matched": (
            result.already_matched + top250.already_matched + variety.already_matched + anime.already_matched
        ),
        "source": settings.trending_source,
        "item_ids": sorted(hot_item_ids | top250_item_ids | variety_item_ids),
        "hot_items": len(hot_item_ids),
        "top250_items": len(top250_item_ids),
        "variety_items": len(variety_item_ids),
        "anime": {
            "seasonal": anime.seasonal,
            "classic_global": anime.classic_global,
            "classic_cn": anime.classic_cn,
            "migration_dry_run": anime.legacy_migration,
            "migration_report": anime.migration_report,
        },
        "failed": (
            len(source_failures)
            + len(generated.errors)
            + int(not refresh.get("ok"))
            + int(not anime_library.get("ok"))
            + int(not variety_library.get("ok"))
        ),
        "status": (
            "partial"
            if source_failures
            or generated.errors
            or not refresh.get("ok")
            or not anime_library.get("ok")
            or not variety_library.get("ok")
            else "success"
        ),
        "source_failures": source_failures,
        "generation_error_details": generated.errors[:20],
        "generated": generated.strm_files,
        "removed": generated.removed,
        "refresh": refresh,
        "anime_library": anime_library,
        "variety_library": variety_library,
    }


async def op_search_index() -> dict:
    sync_failed = False
    settings = await _settings()
    factory = get_session_factory()
    async with factory() as channel_session:
        try:
            await sync_pansou_if_due(channel_session)
            await channel_session.commit()
        except Exception as exc:  # noqa: BLE001
            await channel_session.rollback()
            sync_failed = True
            logger.exception("PanSou channel synchronization failed; using stored channels")
            try:
                config = await get_search_source_config(channel_session)
                config.last_sync_error = redact_text(str(exc) or type(exc).__name__)
                await channel_session.commit()
            except Exception:  # noqa: BLE001
                await channel_session.rollback()
        channels = await enabled_search_channels(channel_session)
    client = IndependentSearchClient(settings, channels=channels)
    if not client.configured:
        return {"status": "skipped", "skipped": True, "phase": "没有启用的搜索频道"}
    # Wait for catalog work; returning here used to silently consume this cron run.
    async with search_index_lock, expand_lock:
        async with factory() as session:
            outcome = {}
            seen, inserted = await prefetch_search_index(session, settings, client, outcome=outcome)
            await session.commit()
            outcome["failed"] = int(outcome.get("failed") or 0) + int(sync_failed)
            return {"completed": seen, "total": seen, "success": outcome.get("succeeded_channels", 0), "inserted": inserted, **outcome}


def _json_dict(raw: str | None) -> dict:
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


async def op_supplement(*, target_ids: set[str] | None = None, publish: bool = True, report_key: str = "catalog_supplement") -> dict:
    settings = await _settings()
    factory = get_session_factory()
    async with factory() as channel_session:
        channels = await enabled_search_channels(channel_session, media_only=True)
    search_client = IndependentSearchClient(settings, channels=channels)
    tmdb = TMDBClient(settings)
    adapter = get_quark_adapter(settings)
    if not isinstance(adapter, DirectQuarkAdapter):
        return {"status": "skipped", "skipped": True, "phase": "资源补库需要 direct 网盘模式"}
    async with factory() as config_session:
        update_state = await config_session.get(TaskState, "tmdb_sync")
        include_catalog = bool(_json_dict(update_state.task_config).get("auto_catalog")) if update_state else False
    paused_watchlist = select(WatchlistEntry.id).where(
        WatchlistEntry.target_id == CatalogTarget.id,
        WatchlistEntry.paused.is_(True),
    ).exists()
    active_repair = select(PlaybackRepairJob.id).join(
        MediaFile, MediaFile.id == PlaybackRepairJob.media_file_id,
    ).where(
        MediaFile.media_item_id == CatalogTarget.matched_media_item_id,
        PlaybackRepairJob.status.notin_(["success", "failed"]),
    ).exists()
    scope = [~paused_watchlist, ~active_repair]
    if target_ids is not None:
        scope.append(CatalogTarget.id.in_(target_ids))
    elif not include_catalog:
        scope.append(or_(CatalogTarget.source == "repair", CatalogTarget.matched_media_item_id.is_not(None), select(WatchlistEntry.id).where(
            WatchlistEntry.target_id == CatalogTarget.id, WatchlistEntry.paused.is_(False),
        ).exists()))
    from internal.library_maintenance import prefetch_if_due
    await prefetch_if_due(op_search_index)
    now = datetime.now(timezone.utc)
    async with factory() as counter_session:
        ready_total = int((await counter_session.execute(
            select(func.count()).select_from(CatalogTarget).where(
                CatalogTarget.status.in_([CatalogTargetStatus.pending, CatalogTargetStatus.not_found]), *scope,
                or_(CatalogTarget.next_search_at.is_(None), CatalogTarget.next_search_at <= now),
            )
        )).scalar() or 0)
        queue_total = int((await counter_session.execute(
            select(func.count()).select_from(CatalogTarget).where(
                CatalogTarget.status.in_([CatalogTargetStatus.pending, CatalogTargetStatus.not_found]), *scope,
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
                progress_session, report_key, status="running" if current_task_owner.get() else None,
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
                progress_session, report_key, status="running" if current_task_owner.get() else None,
                phase=f"正在验证本批资源 {done}/{batch_total}",
                completed=expansion_attempted + done,
                total=current_batch_total,
            )
            await progress_session.commit()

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
        ) if include_catalog and target_ids is None else ExpandResult()
        expansion_attempted = expanded.items_scanned
        # Persist expanded shares before beginning the next remote-search phase.
        await session.commit()
        result = None
        if search_enabled:
            quark = DirectQuarkAdapter(settings, authenticated=False)
            try:
                result = await supplement_catalog(
                    session, settings, search_client,
                    quark, tmdb,
                    limit=max(1, settings.catalog_supplement_batch_size),
                    progress_callback=progress,
                    include_catalog=include_catalog,
                    target_ids=target_ids,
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
        generated = GenerateResult()
        if affected_item_ids and publish:
            async with factory() as progress_session:
                await update_task_progress(
                    progress_session, report_key, status="running" if current_task_owner.get() else None,
                    phase="正在生成媒体目录",
                    completed=current_batch_total,
                    total=current_batch_total,
                )
                await progress_session.commit()
            async with expand_lock:
                generated = await CatalogGenerator(session, settings).generate_all(
                    item_ids=affected_item_ids
                )
                await session.commit()
            async with factory() as progress_session:
                await update_task_progress(
                    progress_session, report_key, status="running" if current_task_owner.get() else None,
                    phase="正在提交本批结果",
                    completed=current_batch_total,
                    total=current_batch_total,
                )
                await progress_session.commit()
    refresh = None
    if affected_item_ids and publish:
        emby = EmbyClient(settings)
        if emby.enabled and generated.paths:
            refresh = await emby.notify_media_updated(generated.paths)
    if matched > 0 and affected_item_ids:
        try:
            from internal.discovery.douban_wish import resolve_wish_trigger_users
            from internal.incidents import send_ingest_summary_notification
            async with factory() as notify_session:
                item_rows = (
                    await notify_session.execute(
                        select(MediaItem.id, MediaItem.title, MediaItem.poster_path)
                        .where(MediaItem.id.in_(list(affected_item_ids)[:20]))
                        .order_by(MediaItem.title)
                    )
                ).all()
                titles = [str(r[1]) for r in item_rows if r[1]]
                poster_row = next((r for r in item_rows if r[2]), item_rows[0] if item_rows else None)
                wish_users = await resolve_wish_trigger_users(
                    notify_session,
                    media_item_ids=list(affected_item_ids),
                )
                if wish_users:
                    source_label = f"资源自动补库（触发来源：豆瓣想看 · {'、'.join(wish_users)}）"
                else:
                    source_label = "资源自动补库"
                await send_ingest_summary_notification(
                    notify_session,
                    titles=titles,
                    total_new=matched,
                    source_label=source_label,
                    poster_item_id=str(poster_row[0]) if poster_row else None,
                    poster_path=str(poster_row[2]) if poster_row and poster_row[2] else None,
                )
        except Exception:  # noqa: BLE001
            logger.debug("Best-effort ingest summary notification skipped", exc_info=True)
    generation_errors = len(generated.errors) if affected_item_ids and publish else 0
    refresh_failed = int(refresh is not None and not refresh.get("ok"))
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
        "failed": len(expanded.errors) + len(search_errors) + generation_errors + refresh_failed,
        "status": "partial" if ready_total and not search_enabled else (
            "partial" if generation_errors or refresh_failed else (
                "partial" if (expanded.errors or search_errors) and work_progressed else
                "failed" if expanded.errors or search_errors else "success"
            )
        ),
        "phase": "搜索依赖未配置，仅完成分享展开" if ready_total and not search_enabled else None,
        "generation_errors": generation_errors,
        "errors": [*expanded.errors, *search_errors, *(generated.errors if affected_item_ids and publish else [])][:20],
        "refresh": refresh,
        "item_ids": sorted(affected_item_ids),
        "not_found": result.not_found if result else 0,
        "shares_scanned": expanded.items_scanned,
        "shares_expanded": expanded.items_expanded,
        "share_files_created": expanded.files_created,
    }


async def op_catalog_metadata(*, report_key: str = "catalog_metadata", publish: bool = True) -> dict:
    settings = await _settings()
    tmdb = TMDBClient(settings)
    if not tmdb.configured:
        return {"status": "skipped", "skipped": True, "phase": "未配置 TMDB，无法补全元数据"}
    factory = get_session_factory()
    async with factory() as count_session:
        item_ids = list(
            (
                await count_session.execute(
                    select(MediaItem.id)
                    .where(
                        MediaItem.status == ItemStatus.active,
                        MediaItem.tmdb_id.is_not(None),
                        or_(
                            MediaItem.extra_meta.is_(None),
                            ~MediaItem.extra_meta.contains('"metadata_unavailable":true'),
                        ),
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
    affected_ids: set[str] = set()
    incomplete = 0
    errors: list[str] = []
    batch_size = 20
    for offset in range(0, len(item_ids), batch_size):
        batch_ids = item_ids[offset : offset + batch_size]
        async with expand_lock, factory() as session:
            items = list(
                (
                    await session.execute(
                        select(MediaItem)
                        .where(MediaItem.id.in_(batch_ids))
                        .options(
                            selectinload(MediaItem.files).selectinload(MediaFile.sources),
                            selectinload(MediaItem.files).selectinload(MediaFile.episode),
                        )
                    )
                ).scalars()
            )
            result = await enrich_metadata_batch(session, tmdb, items)
            await session.commit()
        affected_ids.update(result.item_ids)
        hydrated += result.hydrated
        incomplete += result.incomplete
        errors.extend(result.errors)
        async with factory() as progress_session:
            await update_task_progress(
                progress_session,
                report_key,
                status="running",
                phase=(
                    "正在补齐元数据并校验剧集 "
                    f"{min(offset + batch_size, len(item_ids))}/{len(item_ids)}"
                ),
                completed=min(offset + batch_size, len(item_ids)),
                total=len(item_ids),
            )
            await progress_session.commit()

    if not publish:
        return {"completed": len(item_ids), "total": len(item_ids), "success": hydrated,
                "failed": len(errors), "incomplete": incomplete, "errors": errors[:20],
                "item_ids": sorted(affected_ids)}

    from internal.generator.catalog_generator import GenerateResult
    generated = GenerateResult()
    for offset in range(0, len(item_ids), batch_size):
        async with factory() as progress_session:
            await update_task_progress(
                progress_session,
                report_key,
                status="running",
                phase=f"正在发布媒体目录 {min(offset + batch_size, len(item_ids))}/{len(item_ids)}",
            )
            await progress_session.commit()
        async with expand_lock, factory() as session:
            batch = await CatalogGenerator(session, settings).generate_all(
                item_ids=set(item_ids[offset:offset + batch_size]),
                fetch_episode_metadata=False,
            )
            await session.commit()
        generated.errors.extend(batch.errors)
        generated.paths.extend(batch.paths)
        await asyncio.sleep(0)

    refresh_updates = 0
    refresh_failures = 0
    emby = EmbyClient(settings)
    if generated.paths and emby.enabled:
        refresh = await emby.notify_media_updated(generated.paths)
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
    artwork_batch_size = 20
    total_work = len(item_ids) + len(artwork_item_ids)
    for offset in range(0, len(artwork_item_ids), artwork_batch_size):
        batch_ids = artwork_item_ids[offset : offset + artwork_batch_size]
        async with expand_lock, factory() as session:
            artwork = await CatalogGenerator(session, settings).backfill_artwork(
                set(batch_ids)
            )
            await session.commit()
        artwork_cached += artwork.artwork_items
        artwork_failed += artwork.artwork_failures
        artwork_images += artwork.images
        if artwork.paths and emby.enabled:
            refresh = await emby.notify_media_updated(artwork.paths)
            refresh_updates += int(refresh.get("updated") or 0)
            refresh_failures += 0 if refresh.get("ok") else 1
        async with factory() as progress_session:
            artwork_completed = min(
                offset + artwork_batch_size, len(artwork_item_ids)
            )
            await update_task_progress(
                progress_session,
                report_key,
                status="running",
                phase=(
                    "正在缓存本地封面并刷新 Emby "
                    f"{artwork_completed}/{len(artwork_item_ids)}"
                ),
                completed=len(item_ids) + artwork_completed,
                total=total_work,
            )
            await progress_session.commit()

    local_refresh = await emby.refresh_missing_local_metadata() if emby.enabled else {"ok": True, "skipped": True, "updated": 0}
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
        "errors": [*errors, *generated.errors][:20],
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


async def sync_ordered_emby_collections() -> None:
    """Keep managed ordered Emby collections (curated Douban charts & Douban Wish) synced with Redis."""
    from internal.discovery.douban_collections import (
        reconcile_all_douban_collections,
    )
    from internal.discovery.douban_wish import reconcile_douban_wish_emby_collection
    from internal.emby.collection_order import load_all_collection_orders

    settings = await _settings()
    emby = EmbyClient(settings)
    if not emby.enabled:
        return
    factory = get_session_factory()
    try:
        async with factory() as session:
            summary = await reconcile_all_douban_collections(
                session,
                settings,
                emby=emby,
                refresh_source=False,
            )
            await session.commit()
        if summary.get("ok"):
            logger.info(
                "Douban curated Emby collections synced enabled=%s synced=%s removed=%s root_order=%s",
                summary.get("enabled_count"),
                summary.get("synced"),
                summary.get("removed"),
                summary.get("root_order_published"),
            )
    except Exception:  # noqa: BLE001
        logger.warning("Douban curated Emby collections maintenance skipped", exc_info=True)

    # Self-heal per-user Douban Wish proxy ownership & empty default covers if Redis restarted or new Emby users joined.
    try:
        from internal.emby.collection_order import load_all_wish_owners

        existing_rules = await load_all_collection_orders()
        existing_owners = await load_all_wish_owners()
        has_wish_rule = any(
            rule.kind == "douban_wish" or rule.kind.startswith("douban_wish:")
            for rule in existing_rules.values()
        )
        if not existing_owners or not has_wish_rule:
            from internal.catalog.coordination import catalog_transaction

            async with factory() as session:
                async with catalog_transaction(session):
                    await reconcile_douban_wish_emby_collection(
                        session,
                        settings,
                        emby=emby,
                        only_if_dirty=False,
                        notify_new_ready=False,
                    )
    except Exception:  # noqa: BLE001
        logger.warning("Douban wish Redis order/ownership self-heal skipped", exc_info=True)


async def op_quark_cache_cleanup() -> dict:
    settings = await _settings()
    adapter = get_quark_adapter(settings)
    if not isinstance(adapter, DirectQuarkAdapter):
        return {"status": "skipped", "skipped": True, "phase": "缓存清理需要 direct 网盘模式"}
    factory = get_session_factory()
    async with factory() as session:
        await ensure_task_states(session)
        state = await session.get(TaskState, "quark_cache_cleanup")
        assert state is not None
        try:
            raw_config = json.loads(state.task_config or "{}")
            if not isinstance(raw_config, dict):
                raise ValueError("缓存清理配置必须为 JSON 对象")
            config_payload = raw_config
            config = CacheCleanupConfig.from_dict(config_payload)
        except (TypeError, ValueError) as exc:
            # Fail closed: never guess default retention hours for a destructive cloud-file cleanup task.
            logger.error("Invalid quark_cache_cleanup task_config; aborting safely: %s", exc)
            state.run_payload = None
            await session.commit()
            return {
                "status": "failed",
                "failed": 1,
                "phase": "缓存清理配置无效，已安全中止执行",
                "error": f"缓存清理配置无效：{exc}",
            }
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

        from internal.common.redis import get_redis_client

        result = await cleanup_quark_cache(
            session, adapter, cache_root=settings.quark_cache_root, config=config,
            dry_run=dry_run, candidate_copy_ids=candidate_ids,
            redis=await get_redis_client(),
        )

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

    if result.failure_reasons.get("storage_info_unavailable"):
        phase = "读取夸克实时容量失败，已安全跳过清理"
    elif config.mode == "capacity" and result.target_release_bytes <= 0 and result.candidates == 0:
        phase = "容量处于安全水位，无需清理"
    elif dry_run:
        phase = "dry-run 预览完成"
    else:
        phase = "缓存清理完成"

    return {
        **result.public_dict(),
        "completed": result.scanned,
        "total": result.scanned,
        "success": result.candidates if dry_run else result.deleted,
        "failed": result.failed,
        "phase": phase,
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
            # Persist observed inbox incidents; the scan does not mutate sources.
            await session.commit()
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
    async with expand_lock, factory() as session:
        repaired = await repair_resource_match_audit(
            session,
            previous_report,
            finding_ids=[str(value) for value in finding_ids] if finding_ids else None,
        )
        from internal.catalog.correction import _mark_pending, load_item, republish_item
        for item_id in repaired.media_item_ids:
            await _mark_pending(session, await load_item(session, item_id))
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
    publication_errors = []
    settings = await _settings()
    for index, item_id in enumerate(repaired.media_item_ids):
        async with factory() as session:
            published = await republish_item(session, settings, item_id)
            if published["status"] != "success":
                publication_errors.append(f"{item_id}: {published.get('publication', {}).get('errors') or '目录发布未完成'}")
        async with factory() as session:
            await update_task_progress(session, RESOURCE_MATCH_AUDIT_KEY,
                phase=f"正在撤回错误资源目录 {index + 1}/{len(repaired.media_item_ids)}")
            await session.commit()
    return {
        "completed": repaired.requested,
        "total": repaired.requested,
        "success": repaired.repaired,
        "failed": len(repaired.errors) + len(publication_errors),
        "errors": [*repaired.errors, *publication_errors][:20],
        "phase": (
            f"已重新入队 {repaired.repaired} 条，等待资源补库"
            if repaired.repaired
            else "没有需要重新入队的资源"
        ),
    }


async def op_resource_availability() -> dict:
    from internal.playback.resource_check import check_resources

    settings = await _settings()
    if settings.quark_adapter_mode != "direct":
        return {"skipped": True, "phase": "资源巡检需要 direct 网盘模式"}
    async with get_session_factory()() as session:
        return await check_resources(session, settings)


async def op_library_maintenance() -> dict:
    from internal.library_maintenance import run_library_maintenance
    return await run_library_maintenance(await _settings(),
        availability=op_resource_availability,
        metadata=lambda: op_catalog_metadata(report_key="resource_availability", publish=False),
        repair=op_maintenance_repair)


async def op_maintenance_repair(
    *,
    item_ids: set[str] | None = None,
    report_key: str | None = "resource_availability",
) -> dict:
    async def ready_targets():
        async with get_session_factory()() as session:
            state = await session.get(TaskState, "resource_availability")
            if state is not None and not _json_dict(state.task_config).get("auto_repair", True):
                return set()
            active_repair = select(PlaybackRepairJob.id).join(
                MediaFile, MediaFile.id == PlaybackRepairJob.media_file_id,
            ).where(MediaFile.media_item_id == CatalogTarget.matched_media_item_id,
                    PlaybackRepairJob.status.notin_(["success", "failed", "cancelled", "stopped"])).exists()
            return set((await session.scalars(select(CatalogTarget.id).where(
                CatalogTarget.matched_media_item_id.is_not(None),
                CatalogTarget.status.in_([CatalogTargetStatus.pending, CatalogTargetStatus.not_found]),
                or_(CatalogTarget.next_search_at.is_(None), CatalogTarget.next_search_at <= datetime.now(timezone.utc)),
                ~active_repair,
                *([CatalogTarget.matched_media_item_id.in_(item_ids)] if item_ids is not None else []),
            ))).all())
    from adapters.quark.share_guard import is_share_circuit_open
    target_ids = await ready_targets()
    result = {"completed": 0, "total": 0, "success": 0, "failed": 0}
    started = time.monotonic()
    while target_ids:
        if is_share_circuit_open():
            result["status"] = "partial"
            result["phase"] = "夸克分享接口触发限流，已暂停本轮补源并保留目录"
            break
        batch = await op_supplement(
            target_ids=target_ids,
            publish=False,
            report_key=report_key or "catalog_supplement",
        )
        result["completed"] += int(batch.get("completed") or 0)
        result["total"] = max(result["completed"], result["total"], int(batch.get("total") or 0))
        result["success"] += int(batch.get("success") or 0)
        result["failed"] += int(batch.get("failed") or 0)
        result["errors"] = (result.get("errors", []) + batch.get("errors", []))[:20]
        if is_share_circuit_open():
            result["status"] = "partial"
            result["phase"] = "夸克分享接口触发限流，已暂停本轮补源并保留目录"
            break
        if time.monotonic() - started >= 2400.0:
            result["status"] = "partial"
            result["phase"] = "本轮统一补源已达单次时长上限，已保存进度并继续后续发布"
            break
        remaining = await ready_targets()
        if remaining == target_ids or int(batch.get("work_progressed") or 0) <= 0:
            result["status"] = "partial"
            result["phase"] = "部分补源待重试，对应目录暂时保留"
            break
        target_ids = remaining
    return result


async def op_catalog_update() -> dict:
    from internal.library_maintenance import run_catalog_update
    result = await run_catalog_update(await _settings(),
        synchronize=lambda: op_tmdb_sync(trigger_supplement=False, publish=False),
        prefetch=op_search_index,
        supplement=lambda: run_catalog_supplement(
            allow_disabled=True,
            publish=False,
            wait_for_lock=True,
            report_key="tmdb_sync",
            max_batches=8,
            max_duration_seconds=2400.0,
        ))
    try:
        from internal.discovery.douban_collections import (
            reconcile_all_douban_collections,
        )

        settings = await _settings()
        async with get_session_factory()() as session:
            await reconcile_all_douban_collections(
                session,
                settings,
                refresh_source=True,
            )
            await session.commit()
    except Exception:  # noqa: BLE001
        logger.warning("Post-catalog-update Douban collections sync skipped", exc_info=True)
    return result


async def op_quality_upgrade() -> dict:
    from internal.discovery.quality_upgrade import (
        QUALITY_UPGRADE_TASK_KEY,
        parse_quality_upgrade_config,
        run_quality_upgrade,
    )

    settings = await _settings()
    factory = get_session_factory()
    async with factory() as session:
        await ensure_task_states(session)
        state = await session.get(TaskState, QUALITY_UPGRADE_TASK_KEY)
        assert state is not None
        config = parse_quality_upgrade_config(state.task_config)
        try:
            previous_detail = json.loads(state.result_detail or "{}")
        except (TypeError, ValueError):
            previous_detail = {}
        previous_checked = (
            previous_detail.get("_checked_at")
            if isinstance(previous_detail.get("_checked_at"), dict)
            else {}
        )

    enabled = config.enabled_libraries()
    if not enabled:
        return {
            "status": "skipped",
            "skipped": True,
            "completed": 0,
            "total": 0,
            "success": 0,
            "failed": 0,
            "phase": "未勾选任何需要洗版的媒体库",
        }

    async def _report_progress(
        phase: str, completed: int, total: int, success: int, failed: int
    ) -> None:
        async with factory() as ps:
            await update_task_progress(
                ps,
                QUALITY_UPGRADE_TASK_KEY,
                phase=phase,
                completed=completed,
                total=total,
                success_count=success,
                failure_count=failed,
            )
            await ps.commit()

    async def _check_stop() -> bool:
        async with factory() as cs:
            row = await cs.get(TaskState, QUALITY_UPGRADE_TASK_KEY)
            return bool(row and row.cancel_requested)

    report = await run_quality_upgrade(
        settings,
        config,
        previous_checked_at=previous_checked,
        on_progress=_report_progress,
        is_stop_requested=_check_stop,
    )

    async with factory() as session:
        state = await session.get(TaskState, QUALITY_UPGRADE_TASK_KEY)
        if state is not None:
            state.result_detail = json.dumps(
                report.to_result_detail(),
                ensure_ascii=False,
                separators=(",", ":"),
            )
        if report.upgraded_items > 0:
            try:
                from internal.incidents import send_ingest_summary_notification

                titles = [
                    f"{row['title']}（{row['to_spec']}）"
                    for row in report.recent_upgrades[:8]
                ]
                first_upgrade_id = next(
                    (str(row.get("media_item_id") or "") for row in report.recent_upgrades if row.get("media_item_id")),
                    None,
                )
                await send_ingest_summary_notification(
                    session,
                    titles=titles,
                    total_new=report.upgraded_items,
                    source_label="画质自动洗版",
                    poster_item_id=first_upgrade_id or None,
                )
            except Exception:  # noqa: BLE001
                pass
        await session.commit()

    phase = (
        f"已按要求停止：扫描 {report.scanned} 部，升级 {report.upgraded_items} 部"
        if report.stopped_early
        else f"洗版完成：扫描 {report.scanned} 部，升级 {report.upgraded_items} 部（{report.upgraded_files} 个文件）"
    )
    return {
        "scanned": report.scanned,
        "upgraded_items": report.upgraded_items,
        "upgraded_files": report.upgraded_files,
        "mismatch_fixed": report.mismatch_fixed,
        "completed": report.scanned,
        "total": report.scanned,
        "success": report.upgraded_items,
        "failed": report.errors,
        "phase": phase,
    }


async def op_douban_wish_sync() -> dict:
    from internal.catalog.coordination import catalog_transaction
    from internal.discovery.douban_wish import sync_douban_wish

    settings = await _settings()
    factory = get_session_factory()

    async def _report(phase: str, completed: int, total: int) -> None:
        async with factory() as progress_session:
            await update_task_progress(
                progress_session,
                "douban_wish_sync",
                status="running" if current_task_owner.get() else None,
                phase=phase,
                completed=completed,
                total=total,
            )
            await progress_session.commit()

    target_emby_user_id: str | None = None
    async with factory() as session:
        async with catalog_transaction(session):
            state = await session.get(TaskState, "douban_wish_sync")
            if state is not None and state.run_payload:
                try:
                    run_payload = json.loads(state.run_payload)
                    if isinstance(run_payload, dict):
                        uid = str(run_payload.get("emby_user_id") or "").strip()
                        target_emby_user_id = uid or None
                except (TypeError, ValueError):
                    target_emby_user_id = None
                state.run_payload = None
            report = await sync_douban_wish(
                session,
                settings,
                emby_user_id=target_emby_user_id,
                progress_callback=_report,
            )
            state = await session.get(TaskState, "douban_wish_sync")
            if state is not None and not report.skipped:
                state.result_detail = json.dumps(
                    report.to_summary_dict(),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
        await session.commit()

    if report.skipped:
        return {
            "status": "skipped",
            "skipped": True,
            "completed": 0,
            "total": 0,
            "success": 0,
            "failed": 0,
            "phase": report.phase,
        }
    has_errors = bool(report.errors)
    status = (
        "partial"
        if has_errors and (report.fetched > 0 or report.active_total > 0)
        else ("failed" if has_errors else "success")
    )
    return {
        **report.to_summary_dict(),
        "status": status,
        "completed": report.fetched,
        "total": report.fetched,
        "success": report.in_emby_collection + report.subscribed_new,
        "failed": len(report.errors),
        "phase": report.phase,
    }


OPERATIONS: dict[str, Operation] = {
    "catalog_supplement": op_supplement,
    "tmdb_sync": op_catalog_update,
    "douban_wish_sync": op_douban_wish_sync,
    "quality_upgrade": op_quality_upgrade,
    "quark_cache_cleanup": op_quark_cache_cleanup,
    "resource_availability": op_library_maintenance,
    RESOURCE_MATCH_AUDIT_KEY: op_resource_match_audit,
}


async def _catalog_work_remaining_in_session(
    session,
    *,
    now: datetime | None = None,
) -> bool:
    current = now or datetime.now(timezone.utc)
    update_state = await session.get(TaskState, "tmdb_sync")
    include_catalog = bool(_json_dict(update_state.task_config).get("auto_catalog")) if update_state else False
    paused_watchlist = select(WatchlistEntry.id).where(
        WatchlistEntry.target_id == CatalogTarget.id,
        WatchlistEntry.paused.is_(True),
    ).exists()
    active_repair = select(PlaybackRepairJob.id).join(
        MediaFile, MediaFile.id == PlaybackRepairJob.media_file_id,
    ).where(
        MediaFile.media_item_id == CatalogTarget.matched_media_item_id,
        PlaybackRepairJob.status.notin_(["success", "failed"]),
    ).exists()
    scope = [~paused_watchlist, ~active_repair]
    if not include_catalog:
        scope.append(or_(CatalogTarget.source == "repair", CatalogTarget.matched_media_item_id.is_not(None), select(WatchlistEntry.id).where(
            WatchlistEntry.target_id == CatalogTarget.id, WatchlistEntry.paused.is_(False),
        ).exists()))
    target_count = int(
        (
            await session.execute(
                select(func.count()).select_from(CatalogTarget).where(*scope,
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
    return target_count > 0 or (include_catalog and unresolved_share_count > 0)


async def _catalog_work_remaining() -> bool:
    factory = get_session_factory()
    async with factory() as session:
        return await _catalog_work_remaining_in_session(session)


async def reset_catalog_supplement_idle_schedule(
    *,
    now: datetime | None = None,
    recheck_work: bool = False,
) -> datetime | None:
    """Ensure internal event-driven catalog_supplement has no standalone next_run_at."""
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
        # catalog_supplement is an internal event/workflow-driven task (ensure_task_states enforces paused=True).
        state.paused = True
        state.next_run_at = None
        await session.commit()
    return None


async def run_catalog_supplement(
    *,
    allow_disabled: bool = False,
    request_only: bool = False,
    after_batch: Callable[[dict], Awaitable[None]] | None = None,
    publish: bool = True,
    wait_for_lock: bool = False,
    report_key: str = "catalog_supplement",
    max_batches: int | None = None,
    max_duration_seconds: float | None = None,
) -> dict:
    """Drain productive supplement batches, then return to the idle schedule."""
    if not wait_for_lock and supplement_drain_lock.locked():
        return {"skipped": True}
    async with supplement_drain_lock:
        return await _drain_catalog_supplement(
            allow_disabled=allow_disabled, request_only=request_only,
            after_batch=after_batch, publish=publish, report_key=report_key,
            max_batches=max_batches, max_duration_seconds=max_duration_seconds,
        )


async def _drain_catalog_supplement(
    *,
    allow_disabled: bool = False,
    request_only: bool = False,
    after_batch: Callable[[dict], Awaitable[None]] | None = None,
    publish: bool = True,
    report_key: str = "catalog_supplement",
    max_batches: int | None = None,
    max_duration_seconds: float | None = None,
) -> dict:
    from adapters.quark.share_guard import is_share_circuit_open
    affected_ids: set[str] = set()
    first_batch = True
    batches_run = 0
    started_monotonic = time.monotonic()
    totals = {
        "completed": 0,
        "success": 0,
        "failed": 0,
        "work_progressed": 0,
        "not_found": 0,
        "shares_scanned": 0,
        "shares_expanded": 0,
        "share_files_created": 0,
    }
    errors: list[str] = []
    last_result: dict = {"completed": 0, "total": 0}

    def _aggregate() -> dict:
        if batches_run == 0:
            return {**last_result, "item_ids": sorted(affected_ids)}
        queue_remaining = int(last_result.get("queue_remaining") or 0)
        aggregated = {
            **last_result,
            **totals,
            "total": max(totals["completed"] + queue_remaining, int(last_result.get("total") or 0)),
            "item_ids": sorted(affected_ids),
        }
        if errors:
            aggregated["errors"] = errors[:20]
        if totals["failed"] > 0:
            aggregated["status"] = "partial" if totals["work_progressed"] > 0 or totals["success"] > 0 else "failed"
        elif last_result.get("status") == "partial":
            aggregated["status"] = "partial"
        elif last_result.get("skipped") and batches_run > 1:
            aggregated.pop("skipped", None)
            aggregated["status"] = "success"
        return aggregated

    while True:
        if (
            not first_batch
            and not allow_disabled
            and await _task_paused("catalog_supplement")
        ):
            return _aggregate()
        operation = (
            op_supplement
            if publish and report_key == "catalog_supplement"
            else lambda: op_supplement(publish=publish, report_key=report_key)
        )
        batch = await run_monitored(
            "catalog_supplement",
            operation,
            allow_disabled=allow_disabled, request_only=request_only and first_batch,
        )
        last_result = dict(batch)
        affected_ids.update(batch.get("item_ids", []))
        if batch.get("skipped"):
            return _aggregate()
        batches_run += 1
        for field in totals:
            totals[field] += int(batch.get(field) or 0)
        for err in batch.get("errors") or []:
            if len(errors) < 20:
                errors.append(str(err))
        if after_batch is not None:
            await after_batch({**batch, "item_ids": sorted(affected_ids)})
        if int(batch.get("work_progressed", 0)) <= 0:
            await reset_catalog_supplement_idle_schedule()
            return _aggregate()
        if is_share_circuit_open():
            aggregated = _aggregate()
            aggregated["status"] = "partial"
            aggregated["phase"] = "夸克分享接口触发限流，已保存本轮补库进度并提前进入目录发布"
            return aggregated
        if max_duration_seconds is not None and (time.monotonic() - started_monotonic) >= max_duration_seconds:
            aggregated = _aggregate()
            aggregated["status"] = "partial"
            aggregated["phase"] = f"本轮补库已达单次时长上限（已完成 {batches_run} 批），剩余目标留待下次继续"
            return aggregated
        if max_batches is not None and batches_run >= max_batches:
            aggregated = _aggregate()
            if int(last_result.get("queue_remaining") or 0) > 0:
                aggregated["status"] = "partial"
                aggregated["phase"] = f"本轮已完成 {batches_run} 批补库，剩余目标留待下次继续"
            return aggregated
        if not await _catalog_work_remaining():
            await reset_catalog_supplement_idle_schedule(
                recheck_work=True,
            )
            return _aggregate()
        first_batch = False
        await asyncio.sleep(0)


async def execute_task(key: str, *, allow_disabled: bool = False, request_only: bool = False) -> dict:
    if key == "catalog_supplement":
        return await run_catalog_supplement(allow_disabled=allow_disabled, request_only=request_only)
    return await run_monitored(
        key,
        OPERATIONS[key],
        allow_disabled=allow_disabled, request_only=request_only,
    )


def spawn_background(coroutine) -> asyncio.Task:
    task = asyncio.create_task(coroutine)
    background_tasks.add(task)

    def finished(done):
        background_tasks.discard(done)
        if not done.cancelled() and done.exception() is not None:
            logger.error("background task failed", exc_info=done.exception())

    task.add_done_callback(finished)
    return task


async def control_loop() -> None:
    cancelled_handles: set[asyncio.Task] = set()
    while True:
        cancelled_handles = {task for task in cancelled_handles if not task.done()}
        factory = get_session_factory()
        async with factory() as session:
            await ensure_task_states(session)
            await recover_interrupted_tasks(session)
            rows = (await session.execute(select(TaskState).where(
                TaskState.run_requested.is_(True), TaskState.cancel_requested.is_(False),
            ))).scalars().all()
            keys = [row.key for row in rows if row.key not in running_tasks]
            stop_rows = (await session.execute(select(TaskState).where(
                TaskState.cancel_requested.is_(True),
            ))).scalars().all()
            for row in stop_rows:
                handle = running_task_handles.get(row.key)
                if handle is not None and not handle.done():
                    if handle not in cancelled_handles:
                        handle.cancel()
                        cancelled_handles.add(handle)
                elif row.run_owner is None and row.status != "running":
                    if row.status == "queued":
                        await session.execute(
                            update(TaskState)
                            .where(
                                TaskState.key == row.key,
                                TaskState.run_owner.is_(None),
                                TaskState.status == "queued",
                                TaskState.cancel_requested.is_(True),
                            )
                            .values(
                                status="interrupted",
                                phase="已停止",
                                cancel_requested=False,
                                run_requested=False,
                                retry_requested=False,
                            )
                        )
                    else:
                        # Task already reached a terminal state (e.g. finished concurrently with stop);
                        # clear stale cancel flag without clobbering the terminal outcome.
                        await session.execute(
                            update(TaskState)
                            .where(
                                TaskState.key == row.key,
                                TaskState.run_owner.is_(None),
                                TaskState.status != "running",
                                TaskState.cancel_requested.is_(True),
                            )
                            .values(
                                cancel_requested=False,
                                run_requested=False,
                                retry_requested=False,
                            )
                        )
                # Another process owns running work; only that owner may stop it.
            await session.commit()
        for key in keys:
            if key in OPERATIONS:
                spawn_background(execute_task(key, allow_disabled=True, request_only=True))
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
    from internal.catalog.seed_bootstrap import (
        COLD_START_HELD_TASK_KEYS,
        is_seed_cold_start_hold_active,
    )

    factory = get_session_factory()
    async with factory() as session:
        await ensure_task_states(session)
        cold_start_hold = await is_seed_cold_start_hold_active(session)
        states = {
            state.key: state
            for state in (
                await session.execute(
                    select(TaskState).where(TaskState.key.in_(SCHEDULED_TASK_KEYS))
                )
            ).scalars()
        }
        for key in set(TASK_DEFINITIONS) - set(SCHEDULED_TASK_KEYS):
            if scheduler.get_job(key) is not None:
                scheduler.remove_job(key)
        for key in SCHEDULED_TASK_KEYS:
            state = states[key]
            held_for_seed = cold_start_hold and key in COLD_START_HELD_TASK_KEYS
            fingerprint = (*task_schedule_fingerprint(state), held_for_seed)
            stored_next = _utc_timestamp(state.next_run_at)
            job = scheduler.get_job(key)
            if state.paused or held_for_seed:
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
                    misfire_grace_time=1800,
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
            if stored_next != next_run:
                # Optimistic compare-and-set avoids overwriting a concurrent external wake/schedule update.
                match_cond = (
                    TaskState.next_run_at.is_(None)
                    if state.next_run_at is None
                    else TaskState.next_run_at == state.next_run_at
                )
                updated = await session.execute(
                    update(TaskState)
                    .where(
                        TaskState.key == key,
                        TaskState.paused.is_(False),
                        match_cond,
                    )
                    .values(next_run_at=next_run)
                    .execution_options(synchronize_session="fetch")
                )
                if updated.rowcount == 1:
                    published_next_runs[key] = next_run
            else:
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
    from internal.worker_health import publish_heartbeat
    await publish_heartbeat()


async def heartbeat_loop() -> None:
    loop = asyncio.get_running_loop()
    expected = loop.time()
    while True:
        lag = max(0, loop.time() - expected)
        if lag > 5:
            logger.warning("worker event loop delayed seconds=%.1f", lag)
        await heartbeat()
        expected = loop.time() + 10
        await asyncio.sleep(10)


async def watchlist_maintenance_loop() -> None:
    from internal.watchlist import sync_watchlist
    from internal.discovery.douban_wish import reconcile_douban_wish_emby_collection
    from internal.catalog.coordination import catalog_transaction
    factory = get_session_factory()
    while True:
        async with factory() as session:
            async with catalog_transaction(session):
                await sync_watchlist(session)
        try:
            settings = await _settings()
            if EmbyClient(settings).enabled:
                async with factory() as session:
                    async with catalog_transaction(session):
                        await reconcile_douban_wish_emby_collection(
                            session,
                            settings,
                            only_if_dirty=True,
                            notify_new_ready=True,
                        )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Douban wish Emby collection reconcile pass failed", exc_info=True)
        await asyncio.sleep(60)


async def playback_activity_loop() -> None:
    """Watch active Emby playback sessions and push start notifications when opted in."""
    from internal.common.leases import LeaseLost, LeaseUnavailable, RedisLease
    from internal.common.redis import get_redis_client
    from internal.emby.playback_monitor import PlaybackSessionMonitor

    factory = get_session_factory()
    monitor = PlaybackSessionMonitor()
    while True:
        redis = await get_redis_client()
        lease = RedisLease(
            redis,
            "emby:playback_monitor:leader",
            ttl=45,
            allow_local=base_settings.app_env in {"test", "development"},
        )
        try:
            acquired = await lease.acquire()
        except LeaseUnavailable as exc:
            monitor.reset()
            logger.warning("Playback monitor leader lease unavailable (retry in 15s): %s", exc)
            await asyncio.sleep(15)
            continue
        if not acquired:
            monitor.reset()
            await asyncio.sleep(5)
            continue
        try:
            async with lease.keepalive():
                while True:
                    await lease.assert_owned()
                    try:
                        settings = await _settings()
                        async with factory() as session:
                            await monitor.poll_once(session, settings)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.warning("Emby playback monitor poll failed", exc_info=True)
                    await asyncio.sleep(5)
        except LeaseLost:
            monitor.reset()
            await asyncio.sleep(3)
        except LeaseUnavailable as exc:
            monitor.reset()
            logger.warning("Playback monitor lease backend error (retry in 15s): %s", exc)
            await asyncio.sleep(15)
        except asyncio.CancelledError:
            raise
        finally:
            try:
                await lease.release()
            except Exception:  # noqa: BLE001
                pass


async def _deliver_notifications_unlocked(session, **kwargs):
    import inspect
    from internal.incidents import deliver_notifications

    params = inspect.signature(deliver_notifications).parameters
    call_kwargs = {k: v for k, v in kwargs.items() if k in params}
    if "release_locks" in params:
        call_kwargs["release_locks"] = True
    return await deliver_notifications(session, **call_kwargs)


async def notification_delivery_loop() -> None:
    """Fast-path incident notification delivery so playback alerts arrive within seconds."""
    factory = get_session_factory()
    while True:
        try:
            async with factory() as session:
                res = await _deliver_notifications_unlocked(session, limit=5)
                await session.commit()
            if isinstance(res, dict) and res.get("sent", 0) > 0:
                await asyncio.sleep(0.5)
                continue
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("notification delivery pass failed")
        await asyncio.sleep(3)


async def workflow_maintenance_loop() -> None:
    # Catalog work can take minutes; collecting and delivering incidents must not
    # wait for the watchlist's catalog write lock.
    from internal.incidents import sync_incidents
    factory = get_session_factory()
    while True:
        async with factory() as session:
            await sync_incidents(session)
            await session.commit()
        async with factory() as session:
            await _deliver_notifications_unlocked(session)
            await session.commit()
        from internal.library_maintenance import continue_library_cleanup
        spawn_background(continue_library_cleanup(
            await _settings(),
            repair=lambda **kwargs: op_maintenance_repair(report_key=None, **kwargs),
        ))
        await asyncio.sleep(60)


async def cleanup() -> None:
    factory = get_session_factory()
    async with factory() as session:
        await prune_events(session)
        await session.commit()


async def directed_search_loop() -> None:
    """Drain queued searches; the execution module owns claims and recovery."""
    from internal.directed_search_execution import recover_directed_searches

    factory = get_session_factory()
    while True:
        async with factory() as session:
            await recover_directed_searches(session)
            await expire_directed_jobs(session)
            job_id = (await session.execute(select(DirectedSearchJob.id).where(
                DirectedSearchJob.status == DirectedSearchJobStatus.queued,
            ).order_by(DirectedSearchJob.created_at).limit(1))).scalar_one_or_none()
            await session.commit()
        if job_id:
            try:
                await run_directed_search_job(job_id, await _settings())
            except Exception:
                logger.exception("directed search failed id=%s", job_id)
        await asyncio.sleep(2)


async def directed_application_loop() -> None:
    from internal.discovery.directed_application import recover_pending_directed_applications

    while True:
        await recover_pending_directed_applications(await _settings(), limit=5)
        await asyncio.sleep(2)


async def playback_repair_loop() -> None:
    from internal.common.redis import get_redis_client
    from internal.playback.repair import next_repair_id, process_playback_repair

    active: dict[str, asyncio.Task] = {}

    async def execute(job_id):
        try:
            await process_playback_repair(job_id, await _settings(), await get_redis_client())
        except Exception:
            logger.exception("playback repair failed id=%s", job_id)

    while True:
        active = {key: task for key, task in active.items() if not task.done()}
        async with get_session_factory()() as session:
            job_id = await next_repair_id(session, exclude_ids=active) if len(active) < 2 else None
        if job_id:
            task = asyncio.create_task(execute(job_id))
            active[job_id] = task
            background_tasks.add(task)
            task.add_done_callback(background_tasks.discard)
        await asyncio.sleep(2)


async def feishu_bot_loop() -> None:
    """Maintain Feishu WebSocket long connection whenever feishu_app is enabled."""
    from contextlib import suppress
    from internal.common.leases import RedisLease
    from internal.common.redis import get_redis_client
    from internal.feishu.bot import FeishuBotDispatcher
    from internal.common.leases import LeaseUnavailable, RedisLease
    from internal.feishu.ws_client import FEISHU_STATUS_REDIS_KEY, FeishuWSClient
    from internal.incidents import is_feishu_bot_configured, notification_config

    dispatcher = FeishuBotDispatcher()
    backoff = 10

    try:
        while True:
            async with get_session_factory()() as session:
                cfg = await notification_config(session)
            if not is_feishu_bot_configured(cfg):
                backoff = 10
                await asyncio.sleep(15)
                continue

            redis = await get_redis_client()
            settings = await _settings()
            lease = RedisLease(
                redis,
                "feishu:bot:leader",
                ttl=60,
                allow_local=settings.app_env in {"test", "development"},
            )
            try:
                acquired = await lease.acquire()
            except LeaseUnavailable as exc:
                logger.warning("Feishu bot leader lease unavailable (retry in 15s): %s", exc)
                await asyncio.sleep(15)
                continue
            if not acquired:
                await asyncio.sleep(15)
                continue

            fp = (
                cfg.get("feishu_app_id"),
                cfg.get("feishu_app_secret"),
                cfg.get("feishu_api_base"),
            )
            ws_client = FeishuWSClient(
                cfg.get("feishu_app_id") or "",
                cfg.get("feishu_app_secret") or "",
                dispatcher.handle_ws_event,
                api_base=cfg.get("feishu_api_base") or "https://open.feishu.cn",
                redis=redis,
            )
            stop_event = asyncio.Event()

            async def _watch_config() -> None:
                while not stop_event.is_set():
                    await asyncio.sleep(15)
                    try:
                        async with get_session_factory()() as check_db:
                            latest = await notification_config(check_db)
                        latest_fp = (
                            latest.get("feishu_app_id"),
                            latest.get("feishu_app_secret"),
                            latest.get("feishu_api_base"),
                        )
                        if not is_feishu_bot_configured(latest) or latest_fp != fp:
                            logger.info("Feishu bot config changed; cycling WebSocket connection")
                            stop_event.set()
                            return
                    except Exception:  # noqa: BLE001
                        pass

            watcher = asyncio.create_task(_watch_config())
            sleep_after_release = 0
            try:
                async with lease.keepalive():
                    await ws_client.run_once(stop_event)
                backoff = 10
            except asyncio.CancelledError:
                stop_event.set()
                raise
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)[:300]
                logger.warning("Feishu WS connection ended (retry in %ss): %s", backoff, err_msg)
                if redis is not None:
                    with suppress(Exception):
                        await redis.set(
                            FEISHU_STATUS_REDIS_KEY,
                            json.dumps(
                                {
                                    "connected": False,
                                    "app_id": cfg.get("feishu_app_id") or "",
                                    "last_error": err_msg,
                                    "updated_at": int(datetime.now(timezone.utc).timestamp()),
                                },
                                ensure_ascii=False,
                            ),
                            ex=180,
                        )
                if not stop_event.is_set():
                    sleep_after_release = backoff
                    backoff = min(60, backoff * 2)
            finally:
                stop_event.set()
                watcher.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await watcher
                with suppress(Exception):
                    await lease.release()
            if sleep_after_release > 0:
                await asyncio.sleep(sleep_after_release)
    finally:
        await dispatcher.shutdown()


async def supervise_loop(name: str, operation: Callable[[], Awaitable[None]]) -> None:
    """Restart failed pollers with bounded backoff so backend outages do not cause 1s log storms."""
    backoff_steps = (1.0, 2.0, 5.0, 10.0, 15.0)
    failures = 0
    while True:
        started = time.monotonic()
        try:
            await operation()
            raise RuntimeError(f"Worker loop {name} returned unexpectedly")
        except asyncio.CancelledError:
            raise
        except Exception:
            if (time.monotonic() - started) >= 60.0:
                failures = 0
            delay = backoff_steps[min(failures, len(backoff_steps) - 1)]
            failures += 1
            logger.exception("worker loop failed name=%s; restarting in %.0fs", name, delay)
            await asyncio.sleep(delay)


async def run_scheduled(key: str) -> None:
    await execute_task(key)


async def run_maintenance(operation: Callable[[], Awaitable[None]]) -> None:
    task = asyncio.current_task()
    background_tasks.add(task)
    try:
        await operation()
    finally:
        background_tasks.discard(task)


async def shutdown_worker(scheduler, pollers: list[asyncio.Task]) -> None:
    from adapters.quark.factory import shutdown_quark_adapters
    from internal.common.redis import close_redis_client
    from internal.db.base import close_db

    try:
        scheduler.shutdown(wait=False)
    finally:
        await asyncio.sleep(0)
        tasks = {*pollers, *background_tasks, *running_task_handles.values()}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await shutdown_quark_adapters()
        finally:
            try:
                await close_redis_client()
            finally:
                await close_db()


async def main() -> None:
    warn_unknown_env_keys()
    base_settings.media_library_path.mkdir(parents=True, exist_ok=True)
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        await ensure_task_states(session)
        interrupted = await recover_interrupted_tasks(session)
        from internal.playback.repair import stop_exhausted_repairs
        stopped = await stop_exhausted_repairs(session)
        await session.commit()
    if stopped:
        logger.warning("Stopped exhausted playback repairs count=%s", stopped)
    if interrupted:
        logger.warning("Recovered interrupted task states count=%s", interrupted)
    scheduler = AsyncIOScheduler(
        timezone=TASK_TIMEZONE,
        job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 300},
    )
    scheduler.add_job(
        run_maintenance,
        "interval",
        args=[sync_featured_library_order],
        minutes=5,
        id="featured_library_order",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=120,
    )
    scheduler.add_job(
        run_maintenance,
        "interval",
        args=[sync_ordered_emby_collections],
        minutes=30,
        id="ordered_emby_collections",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=600,
        next_run_time=datetime.now(TASK_TIMEZONE),
    )
    scheduler.add_job(
        run_maintenance,
        "interval",
        args=[cleanup],
        hours=6,
        id="cleanup",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    scheduler.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
            signals.append(sig)
        except NotImplementedError:
            pass
    pollers = [
        asyncio.create_task(supervise_loop("heartbeat", heartbeat_loop)),
        asyncio.create_task(supervise_loop("watchlist", watchlist_maintenance_loop)),
        asyncio.create_task(supervise_loop("workflows", workflow_maintenance_loop)),
        asyncio.create_task(supervise_loop("control", control_loop)),
        asyncio.create_task(supervise_loop("schedules", lambda: schedule_monitor(scheduler))),
        asyncio.create_task(supervise_loop("directed-search", directed_search_loop)),
        asyncio.create_task(supervise_loop("directed-application", directed_application_loop)),
        asyncio.create_task(supervise_loop("playback-repair", playback_repair_loop)),
        asyncio.create_task(supervise_loop("notification-delivery", notification_delivery_loop)),
        asyncio.create_task(supervise_loop("playback-activity", playback_activity_loop)),
        asyncio.create_task(supervise_loop("feishu-bot", feishu_bot_loop)),
    ]
    logger.info("StreamWeave worker started")
    try:
        await stop.wait()
    finally:
        try:
            await shutdown_worker(scheduler, pollers)
        finally:
            for sig in signals:
                loop.remove_signal_handler(sig)



if __name__ == "__main__":
    asyncio.run(main())
