"""Full-library availability checks with bounded pages and resumable checkpoints."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import func, or_, select
from sqlalchemy.orm import aliased

from adapters.quark.base import Source
from adapters.quark.direct import DirectQuarkAdapter
from adapters.quark.factory import get_quark_adapter
from adapters.quark.share_guard import is_share_circuit_open
from internal.catalog.coordination import catalog_transaction
from internal.common.logging import redact_text
from internal.db.models import CopyStatus, ItemStatus, MediaFile, MediaSource, PersonalCopy, SourceStatus, TaskState
from internal.discovery.source_health import is_permanent_source_error
from internal.monitoring import update_task_progress
from internal.playback.repair import enqueue_playback_repair

TASK_KEY = "resource_availability"


class ResourceCheckConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    batch_size: int = Field(default=2000, ge=10, le=5000, strict=True)
    concurrency: int = Field(default=3, ge=1, le=8, strict=True)
    auto_repair: StrictBool = True
    check_saved_copies: StrictBool = True


def _confirmed_expiry(error):
    if isinstance(error, httpx.HTTPStatusError):
        # A gateway HTTP error alone does not establish that a share expired.
        try:
            body = error.response.json()
        except ValueError:
            return False
        return isinstance(body, dict) and is_permanent_source_error(body.get("message"))
    return is_permanent_source_error(error)


async def _inspect_share(adapter, sources):
    if not sources:
        return [], None
    source = Source(share_url=sources[0]["share_url"], share_id=sources[0]["share_id"],
                    share_password=next((x["share_password"] for x in sources if x["share_password"]), None))
    async def _list_bounded():
        try:
            return await adapter.list_share_video_files(
                source, max_files=None, max_requests=32
            )
        except TypeError:
            return await adapter.list_share_video_files(source, max_files=None)

    try:
        async with asyncio.timeout(60):
            try:
                videos = await _list_bounded()
            except Exception as first:
                if not _confirmed_expiry(first):
                    raise
                # Two independent confirmations prevent transient provider errors from invalidating live sources.
                try:
                    videos = await _list_bounded()
                except Exception as second:
                    if _confirmed_expiry(second):
                        return sources, None
                    raise
        present = {x["fid"] for x in videos}
        missing = []
        for row in sources:
            if not row["share_file_id"] or row["share_file_id"] in present:
                continue
            async with asyncio.timeout(25):
                checked = await adapter.check_share_file(None, Source(
                    share_url=source.share_url, share_id=source.share_id,
                    share_password=source.share_password, share_file_id=row["share_file_id"],
                    share_parent_id=row["share_parent_id"],
                ))
            if not checked.available:
                if not is_permanent_source_error(checked.message):
                    return [], redact_text(checked.message or "暂时无法确认分享文件状态")
                missing.append(row)
        return missing, None
    except Exception as exc:
        return [], redact_text(str(exc) or type(exc).__name__)[:500]


async def _inspect_copy(adapter, copy_id, filename):
    try:
        async with asyncio.timeout(45):
            personal = await adapter.get_personal_file(None, copy_id)
            if not personal.exists:
                personal = await adapter.get_personal_file(None, copy_id)
                return ("missing", "已转存副本确认不存在") if not personal.exists else ("valid", "")
            validation = await adapter.validate_personal_file(None, copy_id, filename=filename)
            return validation.status, redact_text(validation.message)
    except Exception as exc:
        return "unknown", redact_text(str(exc) or type(exc).__name__)[:500]


async def check_resources(session, settings, *, share_adapter=None, copy_adapter=None):
    """Drain all pages per run, preserving checkpoints until full coverage finishes."""
    state = await session.get(TaskState, TASK_KEY)
    config = ResourceCheckConfig.model_validate_json(state.task_config or "{}")
    previous = json.loads(state.result_detail or "{}")
    available = aliased(MediaSource)
    has_source = select(available.id).where(
        available.media_file_id == MediaFile.id, available.status == SourceStatus.available,
    ).exists()
    eligible = [MediaFile.status == ItemStatus.active, MediaFile.logical_path.is_not(None),
                MediaFile.logical_path != "", MediaSource.provider == "quark",
                MediaSource.share_url.is_not(None), MediaSource.share_url != "",
                or_(MediaSource.status == SourceStatus.available, ~has_source)]
    share_query = select(MediaSource.share_url).join(MediaFile, MediaSource.media_file_id == MediaFile.id).where(*eligible).distinct()
    share_total = await session.scalar(select(func.count()).select_from(share_query.subquery()))
    copy_query = select(PersonalCopy.id, PersonalCopy.media_file_id, PersonalCopy.quark_file_id, MediaFile.filename).join(
        MediaFile, MediaFile.id == PersonalCopy.media_file_id,
    ).where(PersonalCopy.status == CopyStatus.ready, MediaFile.status == ItemStatus.active)
    resume = (previous.get("_scan_version") == 2 and not previous.get("scan_complete")
              and previous.get("_check_saved_copies") == config.check_saved_copies)
    if resume:
        result = previous
    else:
        share_upper = await session.scalar(select(func.max(share_query.subquery().c.share_url)))
        copy_upper = await session.scalar(select(func.max(copy_query.subquery().c.id))) if config.check_saved_copies else None
        copy_total = await session.scalar(select(func.count()).select_from(copy_query.subquery())) if config.check_saved_copies else 0
        result = {"checked_shares": 0, "share_total": share_total, "checked_copies": 0,
                  "copy_total": copy_total, "cycle_checked_shares": 0,
                  "invalid_sources": 0, "invalid_copies": 0, "repair_queued": 0,
                  "unknown": 0, "completed": 0, "total": share_total + copy_total,
                  "_scan_version": 2, "_check_saved_copies": config.check_saved_copies,
                  "_share_cursor": "", "_copy_cursor": "",
                  "_share_upper": share_upper, "_copy_upper": copy_upper,
                  "share_cycle_complete": share_upper is None,
                  "copy_cycle_complete": copy_upper is None,
                  "scan_complete": False, "findings": [],
                  "generated_at": datetime.now(timezone.utc).isoformat()}
        if "_workflow" in previous:
            result["_workflow"] = previous["_workflow"]
    await session.commit()
    public = share_adapter or DirectQuarkAdapter(settings, authenticated=False)
    personal = copy_adapter or get_quark_adapter(settings)
    queued_titles = set()

    async def save():
        result["cycle_checked_shares"] = result["checked_shares"]
        result["completed"] = result["checked_shares"] + result["checked_copies"]
        result["scan_complete"] = result["share_cycle_complete"] and result["copy_cycle_complete"]
        result["total"] = max(result["total"], result["completed"])
        if result["scan_complete"]:
            result["total"] = result["completed"]
        progress = await update_task_progress(session, TASK_KEY,
            phase=f"全库巡检：已检查 {result['checked_shares']} 个分享、{result['checked_copies']} 个副本，已安排 {result['repair_queued']} 项补源",
            completed=result["completed"], total=result["total"],
            success_count=result["completed"] - result["unknown"], failure_count=result["unknown"])
        progress.result_detail = json.dumps(result, ensure_ascii=False)
        await session.commit()

    outage = False
    consecutive_error_batches = 0
    try:
        await save()
        while not result["share_cycle_complete"]:
            urls = list((await session.scalars(share_query.where(
                MediaSource.share_url > result["_share_cursor"],
                MediaSource.share_url <= result["_share_upper"],
            ).order_by(MediaSource.share_url).limit(config.batch_size))).all())
            if not urls:
                result["share_cycle_complete"] = True
                result["share_total"] = result["checked_shares"]
                await save()
                break
            rows = (await session.execute(select(
                MediaSource.id, MediaSource.media_file_id, MediaSource.share_url, MediaSource.share_id,
                MediaSource.share_file_id, MediaSource.share_parent_id, MediaSource.share_password,
            ).join(MediaFile, MediaSource.media_file_id == MediaFile.id).where(*eligible, MediaSource.share_url.in_(urls)))).mappings().all()
            groups = {url: [] for url in urls}
            for row in rows:
                groups[row["share_url"]].append(dict(row))
            await session.commit()
            for start in range(0, len(urls), config.concurrency):
                if is_share_circuit_open():
                    outage = True
                    break
                batch = urls[start:start + config.concurrency]
                checked = await asyncio.gather(*(_inspect_share(public, groups[url]) for url in batch))
                affected = set()
                batch_errors = 0
                batch_throttled = 0
                async with catalog_transaction(session):
                    for url, (missing, error) in zip(batch, checked):
                        if error:
                            batch_errors += 1
                            if "403" in error or "429" in error or "风控限流" in error:
                                batch_throttled += 1
                            result["unknown"] += 1
                            if len(result["findings"]) < 20:
                                result["findings"].append({"kind": "unknown_share", "message": error})
                        for observed in missing:
                            source = await session.get(MediaSource, observed["id"], populate_existing=True)
                            file = await session.get(MediaFile, observed["media_file_id"], populate_existing=True)
                            if (source is None or file is None or file.status != ItemStatus.active
                                    or source.share_url != observed["share_url"] or source.share_file_id != observed["share_file_id"]
                                    or source.media_file_id != observed["media_file_id"]):
                                continue
                            if source.status != SourceStatus.invalid:
                                source.status = SourceStatus.invalid
                                result["invalid_sources"] += 1
                            affected.add(file.media_item_id)
                if config.auto_repair:
                    for item_id in sorted(affected):
                        if item_id in queued_titles:
                            continue
                        # A stable representative deduplicates multiple broken shares in one title.
                        file_id = await session.scalar(select(func.min(MediaFile.id)).where(
                            MediaFile.media_item_id == item_id, MediaFile.status == ItemStatus.active,
                            MediaFile.logical_path.is_not(None), MediaFile.logical_path != ""))
                        await session.commit()
                        if file_id and await enqueue_playback_repair(file_id, "定时巡检确认分享或文件失效，自动查找有效来源", resource_only=True):
                            result["repair_queued"] += 1
                            queued_titles.add(item_id)
                all_throttled = batch_errors == len(batch) and batch_throttled > 0
                if not all_throttled and not is_share_circuit_open():
                    result["checked_shares"] += len(batch)
                    result["_share_cursor"] = batch[-1]
                await save()
                if all_throttled:
                    consecutive_error_batches += 1
                else:
                    consecutive_error_batches = 0
                if (
                    is_share_circuit_open()
                    or consecutive_error_batches >= 2
                    or (result["checked_shares"] >= 6 and result["unknown"] == result["checked_shares"])
                ):
                    outage = True
                    break
            if outage:
                break
        while not outage and not result["copy_cycle_complete"]:
            copies = (await session.execute(copy_query.where(
                PersonalCopy.id > result["_copy_cursor"], PersonalCopy.id <= result["_copy_upper"],
            ).order_by(PersonalCopy.id).limit(config.batch_size))).mappings().all()
            await session.commit()
            if not copies:
                result["copy_cycle_complete"] = True
                result["copy_total"] = result["checked_copies"]
                await save()
                break
            for start in range(0, len(copies), config.concurrency):
                batch = copies[start:start + config.concurrency]
                checked = await asyncio.gather(*(_inspect_copy(personal, row["quark_file_id"], row["filename"]) for row in batch))
                broken = []
                copy_batch_unknown = 0
                async with catalog_transaction(session):
                    for observed, (status, message) in zip(batch, checked):
                        if status == "unknown":
                            copy_batch_unknown += 1
                            result["unknown"] += 1
                            if len(result["findings"]) < 20:
                                result["findings"].append({"kind": "unknown_copy", "message": message})
                        elif status in {"invalid", "missing"}:
                            copy = await session.get(PersonalCopy, observed["id"], populate_existing=True)
                            if copy and copy.status == CopyStatus.ready and copy.quark_file_id == observed["quark_file_id"]:
                                copy.status = CopyStatus.missing
                                if status == "invalid":
                                    copy.cleanup_pending = True
                                    if copy.source_id:
                                        bad_src = await session.get(MediaSource, copy.source_id, populate_existing=True)
                                        if bad_src is not None and bad_src.status != SourceStatus.invalid:
                                            bad_src.status = SourceStatus.invalid
                                            result["invalid_sources"] += 1
                                result["invalid_copies"] += 1
                                has_healthy_source = False
                                if status == "missing":
                                    has_healthy_source = (
                                        await session.scalar(
                                            select(MediaSource.id).where(
                                                MediaSource.media_file_id == observed["media_file_id"],
                                                MediaSource.status == SourceStatus.available,
                                                MediaSource.share_file_id.is_not(None),
                                                MediaSource.share_file_id != "",
                                            ).limit(1)
                                        )
                                        is not None
                                    )
                                if not has_healthy_source:
                                    broken.append(observed["media_file_id"])
                if config.auto_repair:
                    for file_id in broken:
                        if await enqueue_playback_repair(
                            file_id,
                            "定时巡检确认已转存副本不可用，自动恢复播放入口",
                            resource_only=True,
                        ):
                            result["repair_queued"] += 1
                if copy_batch_unknown == len(batch) and any(
                    "401" in msg or "Cookie" in msg or "登录" in msg
                    for _, msg in checked
                ):
                    outage = True
                    await save()
                    break
                result["checked_copies"] += len(batch)
                result["_copy_cursor"] = batch[-1]["id"]
                await save()
        await save()
    finally:
        if share_adapter is None:
            await public.aclose()
    phase = (f"全库巡检完成，失效来源 {result['invalid_sources']}，已安排补源 {result['repair_queued']}，待验证 {result['unknown']}"
             if result["scan_complete"] else "上游检查连续失败，全库巡检未完成；已保存断点，继续运行可接着扫描")
    return {**result, "success": result["completed"] - result["unknown"], "failed": result["unknown"],
            "status": "success" if result["scan_complete"] and not result["unknown"] else "partial",
            "phase": phase}
