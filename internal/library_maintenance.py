"""Resumable library workflows; playback repair keeps its independent priority queue."""
from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from internal.catalog.coordination import catalog_transaction
from internal.common.leases import LeaseUnavailable
from internal.common.logging import get_logger, redact_text, safe_dict

logger = get_logger(__name__)


def _json_dict(raw: str | None) -> dict:
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}
from internal.db.base import get_session_factory
from internal.db.models import (
    CatalogTarget, CatalogTargetStatus, MediaFile, MediaItem, PlaybackRepairJob,
    SearchSourceChannel, TaskState, CopyStatus, PersonalCopy, SourceStatus,
)
from internal.emby.client import EmbyClient
from internal.generator.catalog_generator import CatalogGenerator, is_publishable_media
from internal.monitoring import update_task_progress
from internal.task_execution import result_error, result_status

WORKFLOW_STAGES = {
    "resource_availability": {
        "availability": "资源巡检", "metadata": "资料与缺集检查", "repair": "统一补源",
        "publication": "目录校准与孤儿清理", "refresh": "刷新媒体库",
    },
    "tmdb_sync": {"synchronize": "榜单同步", "prefetch": "搜索索引准备", "supplement": "资源补库",
                  "publication": "更新目录", "refresh": "刷新媒体库"},
}


async def _save(key, workflow, phase):
    async with get_session_factory()() as session:
        state = await update_task_progress(session, key, phase=phase)
        detail = _json_dict(state.result_detail)
        detail["_workflow"] = workflow
        state.result_detail = json.dumps(detail, ensure_ascii=False)
        if workflow.get("complete") and state.status == "partial" and all(
                stage.get("status") in {"success", "skipped"} for stage in workflow["stages"].values()):
            state.status = "success"
        await session.commit()


def _workflow_totals(workflow: dict) -> dict:
    stages = list((workflow.get("stages") or {}).values())
    completed = sum(int(stage.get("completed") or 0) for stage in stages)
    total = sum(int(stage.get("total") or stage.get("completed") or 0) for stage in stages)
    success = sum(int((stage.get("result") or {}).get("success") or 0) for stage in stages)
    failed = sum(int(stage.get("failed") or 0) for stage in stages)
    errors: list[str] = []
    for stage in stages:
        for err in (stage.get("result") or {}).get("errors") or []:
            errors.append(str(err))
            if len(errors) >= 20:
                break
        if len(errors) >= 20:
            break
    return {
        "completed": completed,
        "total": max(total, completed),
        "success": success,
        "failed": failed,
        **({"errors": errors} if errors else {}),
    }


async def _run_workflow(key, operations, *, continue_on_partial_stages: set[str] | None = None):
    allow_continue = continue_on_partial_stages or set()
    async with get_session_factory()() as session:
        state = await session.get(TaskState, key)
        previous = _json_dict(state.result_detail if state else None)
        workflow = previous.get("_workflow")
        if not isinstance(workflow, dict):
            workflow = {}
        payload = _json_dict(state.run_payload if state else None)
        if state is not None:
            state.run_payload = None
        await session.commit()
    retry_stage = payload.get("stage")
    if retry_stage is not None and retry_stage not in operations:
        logger.warning("Ignoring unknown workflow retry stage=%r for task=%s", retry_stage, key)
        retry_stage = None
    if workflow.get("complete") and retry_stage is None:
        workflow = {}
    if not isinstance(workflow.get("stages"), dict):
        workflow["stages"] = {}
    workflow.setdefault("started_at", datetime.now(timezone.utc).isoformat())
    if retry_stage:
        keys = list(operations)
        for name in keys[keys.index(retry_stage):]:
            workflow["stages"].pop(name, None)
    workflow["complete"] = False
    for name, operation in operations.items():
        old = workflow["stages"].get(name, {})
        if old.get("status") in {"success", "partial", "skipped"} and old.get("finished"):
            continue
        label = WORKFLOW_STAGES[key][name]
        workflow["stages"][name] = {"status": "running", "label": label}
        await _save(key, workflow, label)
        try:
            result = await operation()
            status = result_status(result)
            # An unfinished availability pass must resume before any destructive phase.
            finished = status not in {"failed", "interrupted"} and (
                name != "availability" or result.get("scan_complete", False))
            non_blocking = name in allow_continue and status in {"failed", "partial"}
            workflow["stages"][name] = {"status": status, "label": label, "finished": finished or non_blocking,
                "completed": result.get("completed", 0), "total": result.get("total", result.get("completed", 0)),
                "failed": result.get("failed", 0),
                "message": redact_text(str(result.get("phase") or result_error(result, status) or "已完成")),
                "result": safe_dict({k: v for k, v in result.items() if k in {
                    "success", "removed", "protected", "pending", "pending_item_ids", "paths",
                    "item_ids", "errors", "repair_queued", "not_found", "scan_complete"}}),
            }
        except Exception as exc:
            workflow["stages"][name] = {"status": "failed", "label": label, "finished": False,
                "message": redact_text(str(exc) or type(exc).__name__)[:1000]}
            await _save(key, workflow, f"{label}失败，可单独重试")
            raise
        await _save(key, workflow, f"{label}：{status}")
        if not finished and not non_blocking:
            return {
                **_workflow_totals(workflow),
                "status": "partial",
                "phase": result.get("phase") or f"{label}未完成，已保存进度",
            }
    workflow["complete"] = True
    await _save(key, workflow, "本轮流程已完成")
    partial = any(s["status"] in {"partial", "failed"} for s in workflow["stages"].values())
    return {
        **_workflow_totals(workflow),
        "status": "partial" if partial else "success",
        "phase": "本轮流程已完成（部分补库受限留待下次重试）" if partial else "本轮流程已完成",
    }


async def _publication(settings, *, item_ids=None, cleanup_hot=False):
    import asyncio

    async with get_session_factory()() as session:
        async with catalog_transaction(session):
            repair_pending = set((await session.scalars(select(MediaFile.media_item_id).join(
                PlaybackRepairJob, PlaybackRepairJob.media_file_id == MediaFile.id,
            ).where(PlaybackRepairJob.status.notin_(["success", "failed"])))).all())
            target_pending = set((await session.scalars(select(CatalogTarget.matched_media_item_id).where(
                CatalogTarget.matched_media_item_id.is_not(None),
                CatalogTarget.status == CatalogTargetStatus.pending,
            ))).all())
            if item_ids is not None:
                repair_pending.intersection_update(item_ids)
                target_pending.intersection_update(item_ids)
            not_found = set((await session.scalars(select(CatalogTarget.matched_media_item_id).where(
                CatalogTarget.status == CatalogTargetStatus.not_found,
                CatalogTarget.matched_media_item_id.is_not(None),
            ))).all())
            saved_files = set((await session.scalars(select(MediaFile.id).join(
                PersonalCopy, PersonalCopy.media_file_id == MediaFile.id,
            ).where(PersonalCopy.status == CopyStatus.ready))).all())

            # Compute publishable and protected item sets in bounded batches so
            # 10k+ title libraries never load the entire catalog ORM into memory at once.
            scan_ids = (
                list(item_ids)
                if item_ids is not None
                else list((await session.scalars(select(MediaItem.id).order_by(MediaItem.id))).all())
            )
            publishable_ids: set[str] = set()
            protected_unpublishable: set[str] = set()
            saved_protected: set[str] = set()
            for start in range(0, len(scan_ids), 500):
                batch_ids = scan_ids[start : start + 500]
                batch_items = (await session.scalars(select(MediaItem).where(
                    MediaItem.id.in_(batch_ids),
                ).options(
                    selectinload(MediaItem.files).selectinload(MediaFile.sources),
                ))).all()
                for item in batch_items:
                    if is_publishable_media(item):
                        publishable_ids.add(item.id)
                        continue
                    if item.id not in not_found or any(
                        source.status != SourceStatus.invalid
                        for file in item.files
                        for source in file.sources
                    ):
                        protected_unpublishable.add(item.id)
                    if any(
                        file.id in saved_files
                        and not any(
                            source.status == SourceStatus.available and source.share_file_id
                            for source in file.sources
                        )
                        for file in item.files
                    ):
                        saved_protected.add(item.id)
                if item_ids is None and len(scan_ids) > 500:
                    session.expire_all()
                await asyncio.sleep(0)

            # Keep pending target protection for items that would otherwise be removed;
            # already-publishable ongoing series should still publish newly added episodes.
            pending = repair_pending | (target_pending - publishable_ids)
            # Metadata failure, absent identity, pending search and unknown sources are
            # not proof that a published directory should be withdrawn.
            protected = pending | protected_unpublishable | saved_protected
            generated = await CatalogGenerator(session, settings).generate_all(
                item_ids=item_ids, preserve_item_ids=protected, fetch_episode_metadata=False,
                cleanup_hot=cleanup_hot, preserve_artwork=True)
        return {"success": generated.strm_files, "failed": len(generated.errors),
                "errors": generated.errors[:20], "removed": generated.removed,
                "protected": len(protected), "pending": len(pending),
                "pending_item_ids": sorted(pending), "paths": generated.paths,
                **({"status": "partial", "phase": f"{len(pending)} 部作品待补源，已保留目录，完成后自动接着处理"} if pending else {})}


async def _refresh(settings, key="resource_availability"):
    async with get_session_factory()() as session:
        state = await session.get(TaskState, key)
        workflow = _json_dict(state.result_detail if state else None).get("_workflow", {})
        if not isinstance(workflow, dict):
            workflow = {}
        paths = list(workflow.get("stages", {}).get("publication", {}).get("result", {}).get("paths", []))
    client = EmbyClient(settings)
    if not client.enabled:
        return {"skipped": True, "phase": "未配置 Emby，跳过刷新"}
    if key == "tmdb_sync":
        anime = await client.sync_anime_library_path()
        if not anime.get("ok"):
            raise RuntimeError(anime.get("message") or "动漫媒体库更新失败")
        if hasattr(client, "sync_variety_library_paths"):
            variety = await client.sync_variety_library_paths()
            if not variety.get("ok"):
                raise RuntimeError(variety.get("message") or "综艺媒体库更新失败")
        paths += [
            "STRM/豆瓣热门电影",
            "STRM/豆瓣热门剧集",
            "STRM/豆瓣热门综艺",
        ]
    if not paths:
        return {"success": 0, "phase": "目录无变更，无需刷新"}
    result = await client.notify_media_updated(paths)
    if not result.get("ok"):
        raise RuntimeError(result.get("message") or "媒体库刷新失败")
    return {"success": result.get("updated", 0)}


async def run_library_maintenance(settings, *, availability, metadata, repair):
    return await _run_workflow("resource_availability", {
        "availability": availability, "metadata": metadata, "repair": repair,
        "publication": lambda: _publication(settings), "refresh": lambda: _refresh(settings),
    })


async def prefetch_if_due(prefetch):
    from internal.discovery.search_sources import active_providers, get_search_source_config

    async with get_session_factory()() as session:
        config = await get_search_source_config(session)
        buckets = active_providers(config.provider)
        cutoff = datetime.now(timezone.utc) - timedelta(hours=6)
        stale = await session.scalar(select(SearchSourceChannel.id).where(
            SearchSourceChannel.provider.in_(buckets),
            SearchSourceChannel.enabled.is_(True),
            (SearchSourceChannel.last_checked_at.is_(None) | (SearchSourceChannel.last_checked_at < cutoff)),
        ).limit(1))
    if not stale:
        return {"skipped": True, "phase": "索引仍有效，复用已有数据"}
    return await prefetch()


async def run_catalog_update(settings, *, synchronize, prefetch, supplement):
    async def publish_updates():
        async with get_session_factory()() as session:
            state = await session.get(TaskState, "tmdb_sync")
            workflow = _json_dict(state.result_detail if state else None).get("_workflow", {})
            stages = workflow.get("stages", {}) if isinstance(workflow, dict) else {}
            sync_stage = stages.get("synchronize") or {}
            sync_skipped = sync_stage.get("status") == "skipped"
            ids = {item_id for name in ("synchronize", "supplement")
                   for item_id in stages.get(name, {}).get("result", {}).get("item_ids", [])}
            if not sync_skipped:
                source = "douban_hot" if settings.trending_source == "douban" else "tmdb_trending"
                ids.update((await session.scalars(select(CatalogTarget.matched_media_item_id).where(
                    CatalogTarget.source == source,
                    CatalogTarget.status == CatalogTargetStatus.matched,
                    CatalogTarget.matched_media_item_id.is_not(None),
                ))).all())
                ids.update((await session.scalars(select(CatalogTarget.matched_media_item_id).where(
                    CatalogTarget.collection_ranks.contains('"douban_top250":'),
                    CatalogTarget.status == CatalogTargetStatus.matched,
                    CatalogTarget.matched_media_item_id.is_not(None),
                ))).all())
                ids.update((await session.scalars(select(CatalogTarget.matched_media_item_id).where(
                    CatalogTarget.collection_ranks.contains('"douban_variety":'),
                    CatalogTarget.status == CatalogTargetStatus.matched,
                    CatalogTarget.matched_media_item_id.is_not(None),
                ))).all())
        if sync_skipped and not ids:
            return {"success": 0, "failed": 0, "removed": 0, "paths": [], "phase": "目录无变更，跳过发布"}
        return await _publication(settings, item_ids=ids, cleanup_hot=not sync_skipped)
    return await _run_workflow("tmdb_sync", {
        "synchronize": synchronize, "prefetch": lambda: prefetch_if_due(prefetch), "supplement": supplement,
        "publication": publish_updates, "refresh": lambda: _refresh(settings, "tmdb_sync"),
    }, continue_on_partial_stages={"supplement"})


async def continue_library_cleanup(settings, *, repair=None):
    """Finish only titles whose repair has settled; never launch another full scan."""
    from internal.common.leases import RedisLease
    from internal.common.redis import get_redis_client

    lease = RedisLease(await get_redis_client(), "task:resource_availability", ttl=60,
                       allow_local=settings.app_env in {"test", "development"})
    if not await lease.acquire():
        return
    try:
        async with lease.keepalive():
            await _continue_cleanup(settings, repair=repair)
    finally:
        with suppress(LeaseUnavailable):
            await lease.release()


async def _continue_cleanup(settings, *, repair=None):
    async with get_session_factory()() as session:
        state = await session.get(TaskState, "resource_availability")
        if not state or state.status in {"queued", "running"}:
            return
        workflow = _json_dict(state.result_detail).get("_workflow", {})
        if not isinstance(workflow, dict):
            return
        publication = workflow.get("stages", {}).get("publication", {})
        pending = set(publication.get("result", {}).get("pending_item_ids", []))
        if not pending:
            return
    if repair is not None:
        with suppress(TimeoutError):
            async with asyncio.timeout(300):
                await repair(item_ids=pending)
    async with get_session_factory()() as session:
        still_pending = set((await session.scalars(select(MediaFile.media_item_id).join(
            PlaybackRepairJob, PlaybackRepairJob.media_file_id == MediaFile.id,
        ).where(
            MediaFile.media_item_id.in_(pending),
            PlaybackRepairJob.status.notin_(["success", "failed", "cancelled", "stopped"]),
        ))).all())
        still_pending.update((await session.scalars(select(CatalogTarget.matched_media_item_id).where(
            CatalogTarget.matched_media_item_id.in_(pending), CatalogTarget.status == CatalogTargetStatus.pending,
        ))).all())
    settled = pending - still_pending
    if not settled:
        return
    # Recheck protection under the catalog lock immediately before publication.
    result = await _publication(settings, item_ids=settled)
    if result["failed"]:
        return
    if result["paths"]:
        client = EmbyClient(settings)
        if client.enabled:
            refresh = await client.notify_media_updated(result["paths"])
            if not refresh.get("ok"):
                return
    publication["result"]["pending_item_ids"] = sorted(still_pending | (settled & set(result["pending_item_ids"])))
    publication["result"]["pending"] = len(publication["result"]["pending_item_ids"])
    if not publication["result"]["pending"] and not publication.get("failed"):
        publication["status"] = "success"
        publication["message"] = "补源后的目录更新已完成"
        repair_stage = workflow.get("stages", {}).get("repair")
        if repair_stage and repair_stage.get("status") == "partial" and not repair_stage.get("failed"):
            repair_stage["status"] = "success"
            repair_stage["message"] = "补源已完成"
    await _save("resource_availability", workflow, "补源完成后的目录更新已处理")
