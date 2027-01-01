"""Durable directed-search publication, with checkpoints around external effects."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import hashlib
import json
import secrets
from typing import Any

import httpx
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.leases import ActivityLease, LeaseLost, LeaseUnavailable, RedisLease
from internal.catalog.coordination import catalog_write
from internal.common.logging import get_logger, redact_text, safe_dict
from internal.config.settings import Settings
from internal.db.base import get_session_factory
from internal.db.models import (
    CopyStatus, DirectedSearchApplication, DirectedSearchJob, DirectedSearchJobStatus,
    DirectedSearchResult, DirectedSearchResultStatus, ItemStatus, MediaEpisode, MediaFile,
    MediaItem, MediaSource, MediaType, PersonalCopy, SourceStatus, TransferJob, ResourceRejection,
)
from internal.discovery import directed_search as discovery
from internal.discovery.resource_matching import movie_video_is_serialized

logger = get_logger("directed_application")
PHASE_LABELS = {
    "prepare": "准备资源", "transfer": "转存并验证单集", "catalog": "更新媒体来源",
    "generate": "更新媒体目录", "refresh": "通知 Emby 刷新", "cleanup": "清理旧记录与缓存",
    "done": "应用完成",
    "abandoned": "已放弃，未发布的缓存留待安全清理",
}
_execution_lease: ContextVar[RedisLease | None] = ContextVar("directed_application_lease", default=None)
_catalog_lease: ContextVar[RedisLease | None] = ContextVar("directed_catalog_lease", default=None)


class ApplicationDeferred(RuntimeError):
    """A safe, retryable pause, including active playback or pending publication."""


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def application_payload(row: DirectedSearchApplication) -> dict[str, Any]:
    return {
        "id": row.id, "job_id": row.job_id, "status": row.status, "phase": row.phase,
        "phase_label": PHASE_LABELS.get(row.phase, row.phase), "error": row.error,
        "attempts": row.attempts, "next_retry_at": row.next_retry_at,
        "can_retry": row.active_key is not None and row.status in {"failed", "partial"},
        "can_cancel": row.active_key is not None and row.status in {"failed", "partial"}
        and row.phase in {"prepare", "transfer", "catalog"},
        "result": discovery._json_object(row.result), "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


async def latest_application(session: AsyncSession, job_id: str):
    return await session.scalar(
        select(DirectedSearchApplication).where(DirectedSearchApplication.job_id == job_id)
        .order_by(DirectedSearchApplication.created_at.desc(), DirectedSearchApplication.id.desc())
        .limit(1)
    )


def _identity(job: DirectedSearchJob) -> str:
    if job.media_item_id:
        return f"item:{job.media_item_id}"
    if job.tmdb_id:
        namespace = "movie" if job.media_type == MediaType.movie else "series"
        return f"tmdb:{namespace}:{job.tmdb_id}"
    raise ValueError("媒体条目尚未选择")


async def _existing_item(session, job):
    if job.media_item_id:
        return await session.get(MediaItem, job.media_item_id)
    if not job.tmdb_id:
        return None
    rows = list((await session.scalars(select(MediaItem).where(
        MediaItem.tmdb_id == job.tmdb_id
    ).order_by(MediaItem.created_at, MediaItem.id))).all())
    return next((item for item in rows if (item.media_type == MediaType.movie) ==
                 (job.media_type == MediaType.movie)), None)


async def _checkpoint(session, row):
    """Fence catalog and phase changes before committing the same transaction."""
    lease = _execution_lease.get()
    if lease is None:
        raise RuntimeError("Application execution lease is required")
    await lease.assert_owned()
    catalog = _catalog_lease.get()
    if catalog is not None:
        await catalog.assert_owned()
    changed = await session.execute(update(DirectedSearchApplication).where(
        DirectedSearchApplication.id == row.id,
        DirectedSearchApplication.run_owner == lease.token,
    ).values(updated_at=datetime.now(timezone.utc)).execution_options(synchronize_session=False))
    if changed.rowcount != 1:
        await session.rollback()
        raise LeaseLost("应用任务已经由其他执行器接管")
    await session.commit()


@asynccontextmanager
async def _catalog_phase(session, row):
    await _checkpoint(session, row)
    async with catalog_write() as lease:
        token = _catalog_lease.set(lease)
        try:
            yield
        finally:
            _catalog_lease.reset(token)


async def _results(session: AsyncSession, job_id: str, ids: list[str]):
    rows = list((await session.scalars(
        select(DirectedSearchResult).where(
            DirectedSearchResult.job_id == job_id, DirectedSearchResult.id.in_(ids)
        )
    )).all())
    by_id = {row.id: row for row in rows}
    if not ids or len(by_id) != len(ids):
        raise ValueError("搜索结果不存在")
    return [by_id[value] for value in ids]


def _validate_coverage(job, results, *, allow_partial: bool = False):
    if any(row.status == DirectedSearchResultStatus.invalid for row in results):
        raise ValueError("候选中包含已失效资源")
    if job.scope == "episode" and len(results) != 1:
        raise ValueError("单集替换只能选择一个候选")
    if job.media_type == MediaType.movie and len(results) != 1:
        raise ValueError("电影只能应用一个已验证候选")
    if job.media_type == MediaType.movie and movie_video_is_serialized(
        results[0].candidate_title,
        {"file_name": results[0].filename, "relative_path": results[0].relative_path},
    ):
        raise ValueError("电影候选包含短剧或分集文件，请重新搜索电影正片")
    can_partial = (
        bool(allow_partial)
        and job.scope == "item"
        and job.media_type in {MediaType.tv, MediaType.anime}
    )
    if len(results) == 1:
        is_complete = (
            results[0].coverage_status == "complete"
            and results[0].status in {
                DirectedSearchResultStatus.verified, DirectedSearchResultStatus.applied,
            }
        )
        if not is_complete:
            if not can_partial:
                raise ValueError("该候选尚未通过完整性验证")
            ep_map = discovery._json_object(results[0].episode_map)
            if not ep_map:
                raise ValueError("该候选未识别出任何有效剧集，无法入库")
    else:
        coverage, _ = discovery.combine_result_coverage(results)
        if not coverage.get("expected_total"):
            raise ValueError("元数据缺少可靠的已播集数信息")
        if coverage.get("missing_total"):
            if not can_partial:
                raise ValueError("候选组合后仍有缺集")
            if not coverage.get("found_total"):
                raise ValueError("候选组合未识别出任何有效剧集，无法入库")


async def _validate_rejections(session, job, results):
    media_types = (
        [MediaType.tv, MediaType.anime]
        if job.media_type in {MediaType.tv, MediaType.anime}
        else [job.media_type]
    )
    rejected = await session.scalar(select(ResourceRejection.id).where(
        ResourceRejection.media_type.in_(media_types),
        ResourceRejection.tmdb_id == job.tmdb_id,
        ResourceRejection.share_url.in_([row.share_url for row in results]),
    ).limit(1))
    if rejected is not None:
        raise ValueError("候选分享已被人工确认为此作品的错误资源，请重新搜索")


async def enqueue_application(job_id, result_ids, token, settings: Settings, *, allow_partial: bool = False):
    ids = list(dict.fromkeys([result_ids] if isinstance(result_ids, str) else result_ids))
    digest = hashlib.sha256(f"{job_id}:{token}".encode()).hexdigest()
    async with get_session_factory()() as session:
        existing = await session.scalar(select(DirectedSearchApplication).where(
            DirectedSearchApplication.confirmation_hash == digest
        ))
        if existing:
            if json.loads(existing.result_ids) != ids:
                raise ValueError("搜索结果与预览确认内容不一致")
            return application_payload(existing)
        job = await session.scalar(select(DirectedSearchJob).where(
            DirectedSearchJob.id == job_id
        ).with_for_update())
        if not job:
            raise ValueError("定向搜索任务不存在")
        # A competing request may have committed between the first lookup and
        # this row lock. Re-read its durable result before checking the token.
        existing = await session.scalar(select(DirectedSearchApplication).where(
            DirectedSearchApplication.confirmation_hash == digest
        ))
        if existing:
            if json.loads(existing.result_ids) != ids:
                raise ValueError("搜索结果与预览确认内容不一致")
            return application_payload(existing)
        if job.status not in {DirectedSearchJobStatus.success, DirectedSearchJobStatus.partial}:
            raise ValueError("只有已完成且未取消的搜索可以应用")
        if _as_utc(job.expires_at) <= datetime.now(timezone.utc):
            raise ValueError("搜索结果已经过期，请重新搜索")
        if not token or not secrets.compare_digest(job.confirmation_token or "", token):
            raise ValueError("确认凭证无效或已过期")
        if json.loads(job.selected_result_ids or "[]") != ids:
            raise ValueError("搜索结果与预览确认内容不一致")
        results = await _results(session, job_id, ids)
        _validate_coverage(job, results, allow_partial=allow_partial)
        await _validate_rejections(session, job, results)
        if settings.quark_adapter_mode != "direct":
            raise ValueError("当前夸克适配器不支持入库")
        item = await _existing_item(session, job)
        if item and not job.media_item_id:
            job.media_item_id, job.mode = item.id, "upgrade"
        identity = _identity(job)
        conflict_keys = {identity}
        if job.tmdb_id:
            namespace = "movie" if job.media_type == MediaType.movie else "series"
            conflict_keys.add(f"tmdb:{namespace}:{job.tmdb_id}")
        if item is not None:
            conflict_keys.add(f"item:{item.id}")
        active_conflict = await session.scalar(select(DirectedSearchApplication.id).where(
            DirectedSearchApplication.active_key.in_(conflict_keys),
        ).limit(1))
        if active_conflict is not None:
            raise ValueError("该作品已有未完成的资源应用，请先完成或重试原任务")
        # Consuming the preview and recording the durable request are one transaction.
        claimed = await session.execute(update(DirectedSearchJob).where(
            DirectedSearchJob.id == job_id, DirectedSearchJob.confirmation_token == token,
            DirectedSearchJob.status.in_([DirectedSearchJobStatus.success, DirectedSearchJobStatus.partial]),
            DirectedSearchJob.expires_at > datetime.now(timezone.utc),
        ).values(confirmation_token=None).execution_options(synchronize_session=False))
        if claimed.rowcount != 1:
            await session.rollback()
            replay = await session.scalar(select(DirectedSearchApplication).where(
                DirectedSearchApplication.confirmation_hash == digest
            ))
            if replay and json.loads(replay.result_ids) == ids:
                return application_payload(replay)
            raise ValueError("确认凭证已消费或任务状态已改变")
        row = DirectedSearchApplication(
            job_id=job.id, confirmation_hash=digest, target_key=identity, active_key=identity,
            result_ids=json.dumps(ids), status="queued", phase="prepare",
            state=json.dumps({"allow_partial": bool(allow_partial)}),
        )
        session.add(row)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            replay = await session.scalar(select(DirectedSearchApplication).where(
                DirectedSearchApplication.confirmation_hash == digest
            ))
            if replay and json.loads(replay.result_ids) == ids:
                return application_payload(replay)
            raise ValueError("该作品已有未完成的资源应用，请先完成或重试原任务") from exc
        return application_payload(row)


async def retry_application(application_id: str):
    async with get_session_factory()() as session:
        row = await session.scalar(select(DirectedSearchApplication).where(
            DirectedSearchApplication.id == application_id
        ).with_for_update())
        if not row:
            raise ValueError("应用任务不存在")
        if row.active_key is None or row.status not in {"failed", "partial"}:
            return application_payload(row)
        row.status = "queued"
        row.error = None
        row.next_retry_at = None
        await session.commit()
        await session.refresh(row)
        return application_payload(row)


async def abandon_application(application_id: str, settings: Settings):
    """Release an unpublished failed request without deleting remote files."""
    from internal.common.redis import get_redis_client

    redis = await get_redis_client()
    lease = RedisLease(redis, f"directed-application:{application_id}",
                       allow_local=settings.app_env in {"test", "development"})
    if not await lease.acquire():
        raise ValueError("应用任务正在执行，请等待当前阶段结束")
    try:
        async with lease.keepalive(), catalog_write() as catalog:
            async with get_session_factory()(autoflush=False) as session:
                row = await session.scalar(select(DirectedSearchApplication).where(
                    DirectedSearchApplication.id == application_id
                ).with_for_update())
                if row is None:
                    raise ValueError("应用任务不存在")
                if row.status == "cancelled":
                    return application_payload(row)
                if (row.status not in {"failed", "partial"} or
                        row.phase not in {"prepare", "transfer", "catalog"}):
                    raise ValueError("资源已开始发布或正在执行，必须从当前阶段继续")
                state = discovery._json_object(row.state)
                staged_id = state.get("staged_file_id")
                async with _protect_files([staged_id] if staged_id else [], settings, redis) as protected:
                    if staged_id:
                        await session.execute(update(MediaFile).where(MediaFile.id == staged_id)
                                              .values(status=ItemStatus.invalid))
                        await session.execute(update(PersonalCopy).where(PersonalCopy.media_file_id == staged_id)
                                              .values(status=CopyStatus.missing, cleanup_pending=True))
                    row.status, row.phase = "cancelled", "abandoned"
                    row.active_key, row.run_owner, row.next_retry_at, row.error = None, None, None, None
                    for owned in [lease, catalog, *protected]:
                        await owned.assert_owned()
                    await session.commit()
                    await session.refresh(row)
                    return application_payload(row)
    finally:
        await lease.release()


async def _not_playing(settings: Settings, file_ids: list[str]):
    from internal.emby.client import EmbyClient

    if not file_ids:
        return
    client = EmbyClient(settings)
    async with get_session_factory()() as session:
        paths = list((await session.scalars(select(MediaFile.logical_path).where(
            MediaFile.id.in_(file_ids)
        ))).all())
        unobservable = (
            settings.playback_mode == "redirect" and settings.quark_adapter_mode == "direct"
            and not client.enabled
            and await session.scalar(select(PersonalCopy.id).where(
                PersonalCopy.media_file_id.in_(file_ids), PersonalCopy.last_played_at.is_not(None),
            ).limit(1)) is not None
        )
    if unobservable:
        raise ApplicationDeferred("无法确认直连播放是否结束，请配置 Emby 播放状态后继续")
    # Missing catalog/session paths must remain conservative, but a known
    # unrelated title must not block every application in the library.
    logical_paths = set(paths) if len(paths) == len(file_ids) and all(paths) else None
    try:
        active = await client.has_active_playback(logical_paths)
    except Exception as exc:
        raise ApplicationDeferred("暂时无法确认 Emby 播放状态，等待重试") from exc
    if active:
        raise ApplicationDeferred("当前存在播放会话，停止播放后自动继续")


@asynccontextmanager
async def _protect_files(ids, settings, redis):
    """Serialize with playback starts, then reject already active streams."""
    allow_local = settings.app_env in {"development", "test"}
    async with AsyncExitStack() as stack:
        leases = []
        ids = sorted(set(ids))
        for file_id in ids:
            lease = RedisLease(redis, f"transfer:{file_id}", allow_local=allow_local)
            if not await lease.acquire():
                raise ApplicationDeferred("资源正在转存或播放准备中，等待重试")
            stack.push_async_callback(lease.release)
            await stack.enter_async_context(lease.keepalive())
            leases.append(lease)
            if await ActivityLease(redis, f"playback:active:{file_id}", allow_local=allow_local).is_locked():
                raise ApplicationDeferred("资源正在播放，停止播放后自动继续")
        await _not_playing(settings, ids)
        yield leases


async def _stage_episode(session, row, job, result):
    episode = await session.get(MediaEpisode, job.target_episode_id)
    item = await session.get(MediaItem, job.media_item_id)
    if not episode or not item or episode.media_item_id != item.id:
        raise ValueError("目标剧集已经不存在，请重新选择")
    video = discovery._json_object(result.episode_map).get(
        f"{episode.season_number}x{episode.episode_number}"
    )
    if not video:
        raise ValueError("所选资源不包含目标集")
    specs = discovery._json_object(result.parsed_specs)
    staged = MediaFile(
        media_item_id=item.id, episode_id=episode.id,
        filename=str(video.get("filename") or result.filename),
        file_size=video.get("size") or result.file_size, resolution=specs.get("resolution"),
        codec=specs.get("codec"), hdr_type=specs.get("hdr"), status=ItemStatus.unmatched,
    )
    session.add(staged)
    await session.flush()
    session.add(MediaSource(
        media_file_id=staged.id, provider="quark", source_channel=result.source_channel,
        share_url=result.share_url, share_id=result.share_id or discovery._share_id(result.share_url),
        share_file_id=str(video.get("fid") or result.share_file_id or ""),
        share_parent_id=video.get("parent_id") or result.share_parent_id,
        priority=0, status=SourceStatus.available,
    ))
    state = {"media_item_id": item.id, "episode_id": episode.id, "scope": "episode",
             "staged_file_id": staged.id}
    row.state = json.dumps(state)
    row.phase = "transfer"
    await _checkpoint(session, row)


async def _transfer_episode(session, row, settings, adapter, redis):
    from internal.transfer.service import TransferService

    state = discovery._json_object(row.state)
    service = TransferService(session, adapter=adapter, settings=settings, redis=redis)
    copy, _transfer, error = await service.ensure_transferred(
        state["staged_file_id"], wait=True, verify_existing=True,
    )
    if copy is None:
        raise ValueError(f"新单集转存验证未完成：{redact_text(error or '未知原因')}")
    state["new_copy_id"] = copy.id
    row.state = json.dumps(state)
    row.phase = "catalog"
    await _checkpoint(session, row)


async def _switch_episode(session, row, settings, redis):
    state = discovery._json_object(row.state)
    staged = await session.get(MediaFile, state["staged_file_id"])
    new_copy = await session.get(PersonalCopy, state["new_copy_id"])
    if not staged or not new_copy or new_copy.status != CopyStatus.ready:
        raise ValueError("已验证的新副本不存在，请检查转存状态")
    new_source = await session.scalar(select(MediaSource).where(MediaSource.media_file_id == staged.id))
    old_files = list((await session.scalars(select(MediaFile).where(
        MediaFile.episode_id == state["episode_id"], MediaFile.status == ItemStatus.active,
        MediaFile.id != staged.id,
    ).order_by(MediaFile.created_at, MediaFile.id))).all())
    ids = [file.id for file in old_files]
    await _checkpoint(session, row)
    async with _protect_files(ids, settings, redis) as leases:
        old_copies = list((await session.scalars(select(PersonalCopy).where(
            PersonalCopy.media_file_id.in_(ids), PersonalCopy.status == CopyStatus.ready,
        ))).all()) if ids else []
        old_sources = list((await session.scalars(select(MediaSource).where(
            MediaSource.media_file_id.in_(ids), MediaSource.id != new_source.id,
        ))).all()) if ids else []
        for copy in old_copies:
            copy.status = CopyStatus.missing
        for source in old_sources:
            source.status = SourceStatus.invalid
        await session.flush()
        canonical = old_files[0] if old_files else staged
        if canonical.id != staged.id:
            for name in ("filename", "file_size", "resolution", "codec", "hdr_type"):
                setattr(canonical, name, getattr(staged, name))
            new_source.media_file_id = canonical.id
            new_copy.media_file_id = canonical.id
            new_copy.source_id = new_source.id
            new_copy.fingerprint = canonical.id
            await session.execute(update(TransferJob).where(
                TransferJob.media_file_id == staged.id
            ).values(media_file_id=canonical.id))
            await session.flush()
            await session.execute(delete(MediaFile).where(MediaFile.id == staged.id))
        canonical.status = ItemStatus.active
        canonical.health_status = "unknown"
        canonical.health_detail = None
        canonical.health_checked_at = None
        for duplicate in old_files[1:]:
            duplicate.status = ItemStatus.invalid
        state.update(
            canonical_file_id=canonical.id, old_file_ids=ids[1:],
            old_copy_ids=[copy.id for copy in old_copies],
            old_source_ids=[source.id for source in old_sources],
            new_quark_file_id=new_copy.quark_file_id,
        )
        row.state = json.dumps(state)
        row.phase = "generate"
        for lease in leases:
            await lease.assert_owned()
        await _checkpoint(session, row)


async def _generate(session, row, settings):
    from internal.generator.catalog_generator import CatalogGenerator

    state = discovery._json_object(row.state)
    if row.phase == "generate":
        generated = await CatalogGenerator(session, settings).generate_all(
            item_ids={state["media_item_id"]}, fetch_episode_metadata=False,
        )
        if getattr(generated, "errors", None):
            raise ApplicationDeferred("媒体目录尚未完整生成：" + redact_text("；".join(generated.errors))[:600])
        if generated.strm_files <= 0:
            raise ApplicationDeferred("所选资源尚未生成可发布的 STRM，等待重试")
        state.update(paths=list(generated.paths), generated=generated.strm_files)
        if state.get("scope") == "episode":
            file_obj = await session.get(MediaFile, state["canonical_file_id"])
            item_obj = await session.get(MediaItem, state["media_item_id"])
            if file_obj is not None and item_obj is not None:
                state["canonical_file_found"] = True
                state["canonical_logical_path"] = file_obj.logical_path
                state["media_title"] = item_obj.title
            else:
                state["canonical_file_found"] = False
        row.state = json.dumps(state)
        row.phase = "refresh"
        await _checkpoint(session, row)


async def _refresh(session, row, settings):
    """Run Emby notifications outside the global catalog:write lease and without holding an open DB transaction."""
    from internal.emby.client import EmbyClient

    state = discovery._json_object(row.state)
    if row.phase != "refresh":
        return
    paths = state.get("paths", [])
    canonical_file_found = state.get("canonical_file_found")
    canonical_logical_path = state.get("canonical_logical_path")
    media_title = state.get("media_title")
    if state.get("scope") == "episode" and canonical_file_found is None:
        file_obj = await session.get(MediaFile, state["canonical_file_id"])
        item_obj = await session.get(MediaItem, state["media_item_id"])
        if file_obj is not None and item_obj is not None:
            canonical_file_found = True
            canonical_logical_path = file_obj.logical_path
            media_title = item_obj.title
        else:
            canonical_file_found = False
    # Commit/close any read transaction before long-running Emby HTTP requests.
    await _checkpoint(session, row)
    client = EmbyClient(settings)
    if not getattr(client, "enabled", True):
        refresh = {"ok": True, "skipped": True, "message": "Emby 未配置"}
    elif paths:
        refresh = await client.notify_media_updated(paths)
    else:
        refresh = {"ok": True, "updated": 0}
    if not refresh.get("ok"):
        raise ApplicationDeferred("目录已更新，Emby 刷新未确认，等待重试")
    if state.get("scope") == "episode" and getattr(client, "enabled", False):
        if canonical_file_found:
            stream_refresh = await client.refresh_stream_info(
                canonical_logical_path, media_title
            )
            if not stream_refresh.get("ok"):
                raise ApplicationDeferred("目录已更新，等待 Emby 更新码流信息重试")
    state["emby_refresh"] = safe_dict(refresh)
    row.state = json.dumps(state)
    row.phase = "cleanup"
    await _checkpoint(session, row)


async def _publish(session, row, settings):
    await _generate(session, row, settings)
    await _refresh(session, row, settings)


async def _cleanup(session, row, settings, adapter, redis):
    state = discovery._json_object(row.state)
    if state.get("scope") == "episode":
        for copy_id in list(state.get("old_copy_ids", [])):
            copy = await session.get(PersonalCopy, copy_id)
            if copy:
                file_id, quark_id = copy.media_file_id, copy.quark_file_id
                await _checkpoint(session, row)
                async with _protect_files([file_id], settings, redis) as leases:
                    shared = await session.scalar(select(func.count()).select_from(PersonalCopy).where(
                        PersonalCopy.quark_file_id == quark_id,
                        PersonalCopy.status == CopyStatus.ready, PersonalCopy.id != copy_id,
                    ))
                    await _checkpoint(session, row)
                    if not shared and quark_id != state.get("new_quark_file_id"):
                        for lease in leases:
                            await lease.assert_owned()
                        # A crash after remote deletion leaves the ID pending. The adapter's
                        # delete operation must tolerate an already absent personal file.
                        await adapter.delete_personal_file(None, quark_id)
                        state["old_cache_deleted"] = state.get("old_cache_deleted", 0) + 1
                    await session.execute(delete(PersonalCopy).where(PersonalCopy.id == copy_id))
                    state["old_copy_ids"].remove(copy_id)
                    row.state = json.dumps(state)
                    await _checkpoint(session, row)
            else:
                state["old_copy_ids"].remove(copy_id)
        source_ids = state.get("old_source_ids", [])
        if source_ids:
            await session.execute(delete(TransferJob).where(TransferJob.source_id.in_(source_ids)))
            await session.execute(update(PersonalCopy).where(
                PersonalCopy.source_id.in_(source_ids)
            ).values(source_id=None))
            await session.execute(delete(MediaSource).where(MediaSource.id.in_(source_ids)))
    old_ids = state.get("old_file_ids", [])
    if old_ids:
        # Whole-title replacement deliberately retains the old physical cloud files.
        await session.execute(delete(PersonalCopy).where(PersonalCopy.media_file_id.in_(old_ids)))
        await session.execute(delete(TransferJob).where(TransferJob.media_file_id.in_(old_ids)))
        await session.execute(delete(MediaSource).where(MediaSource.media_file_id.in_(old_ids)))
        await session.execute(delete(MediaFile).where(MediaFile.id.in_(old_ids)))
    result = {key: state[key] for key in (
        "media_item_id", "episode_id", "scope", "generated", "emby_refresh", "old_cache_deleted",
    ) if key in state}
    result["old_cache_cleanup_pending"] = 0
    row.state = json.dumps(state)
    row.result = json.dumps(safe_dict(result), ensure_ascii=False)
    row.status, row.phase, row.active_key = "success", "done", None
    row.run_owner = None
    row.error, row.next_retry_at = None, None
    await session.execute(update(DirectedSearchResult).where(
        DirectedSearchResult.id.in_(json.loads(row.result_ids))
    ).values(status=DirectedSearchResultStatus.applied))
    job = await session.get(DirectedSearchJob, row.job_id)
    job.phase = "资源应用完成"
    await _checkpoint(session, row)


async def run_application(application_id: str, settings: Settings):
    from internal.common.redis import get_redis_client

    allow_local = settings.app_env in {"development", "test"}
    redis = await get_redis_client()
    lease = RedisLease(redis, f"directed-application:{application_id}", allow_local=allow_local)
    if not await lease.acquire():
        return None
    adapter = None
    execution_context = _execution_lease.set(lease)
    try:
        async with lease.keepalive():
            async with get_session_factory()(autoflush=False) as session:
                row = await session.get(DirectedSearchApplication, application_id)
                if row is None or row.status not in {"queued", "running", "partial"}:
                    return application_payload(row) if row else None
                await lease.assert_owned()
                claimed = await session.execute(update(DirectedSearchApplication).where(
                    DirectedSearchApplication.id == application_id,
                    DirectedSearchApplication.status == row.status,
                    DirectedSearchApplication.run_owner == row.run_owner,
                    DirectedSearchApplication.active_key.is_not(None),
                ).values(run_owner=lease.token, status="running", error=None, next_retry_at=None,
                         attempts=DirectedSearchApplication.attempts + 1)
                  .execution_options(synchronize_session=False))
                if claimed.rowcount != 1:
                    await session.rollback()
                    await session.refresh(row)
                    return application_payload(row)
                await lease.assert_owned()
                await session.commit()
                await session.refresh(row)
                try:
                    job = await session.get(DirectedSearchJob, row.job_id)
                    results = await _results(session, row.job_id, json.loads(row.result_ids))
                    adapter = discovery.get_quark_adapter(settings)
                    if not isinstance(adapter, discovery.DirectQuarkAdapter):
                        raise ValueError("当前夸克适配器不支持入库")
                    if row.phase == "prepare":
                        app_allow_partial = bool(discovery._json_object(row.state).get("allow_partial"))
                        _validate_coverage(job, results, allow_partial=app_allow_partial)
                        if job.scope == "episode":
                            async with _catalog_phase(session, row):
                                await _stage_episode(session, row, job, results[0])
                        else:
                            await _prepare_item_metadata(session, row, job, results, settings)
                    if row.phase == "transfer":
                        await _transfer_episode(session, row, settings, adapter, redis)
                    if row.phase == "catalog":
                        async with _catalog_phase(session, row):
                            await _validate_rejections(session, job, results)
                            if job.scope == "episode":
                                await _switch_episode(session, row, settings, redis)
                            else:
                                await _apply_item_catalog(session, row, job, results, settings, adapter, redis)
                    await lease.assert_owned()
                    if row.phase == "generate":
                        async with _catalog_phase(session, row):
                            await _generate(session, row, settings)
                    if row.phase == "refresh":
                        await lease.assert_owned()
                        await _refresh(session, row, settings)
                    if row.phase == "cleanup":
                        async with _catalog_phase(session, row):
                            await _cleanup(session, row, settings, adapter, redis)
                    await session.refresh(row)
                    return application_payload(row)
                except asyncio.CancelledError:
                    # The last committed phase is sufficient to resume after process death.
                    await session.rollback()
                    raise
                except Exception as exc:
                    await session.rollback()
                    row = await session.get(DirectedSearchApplication, application_id)
                    if row.status == "success":
                        return application_payload(row)
                    is_non_retryable_http = (
                        isinstance(exc, httpx.HTTPStatusError)
                        and exc.response is not None
                        and 400 <= exc.response.status_code < 500
                        and exc.response.status_code not in {408, 429}
                    )
                    max_attempts_reached = (
                        int(row.attempts or 0) >= 5
                        and row.phase in {"prepare", "transfer", "catalog"}
                    )
                    retryable = (
                        not is_non_retryable_http
                        and not max_attempts_reached
                        and (
                            isinstance(
                                exc,
                                (ApplicationDeferred, LeaseUnavailable, httpx.HTTPError, TimeoutError, OSError),
                            )
                            or row.phase in {
                                "generate", "refresh", "cleanup",
                            }
                        )
                    )
                    if row.run_owner != lease.token:
                        raise LeaseLost("应用任务已经由其他执行器接管") from exc
                    row.status = "partial" if retryable else "failed"
                    row.error = redact_text(str(exc))[:1000] or type(exc).__name__
                    row.next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=60) if retryable else None
                    await _checkpoint(session, row)
                    await session.refresh(row)
                    logger.warning("Directed application paused id=%s phase=%s error=%s", row.id, row.phase, row.error)
                    return application_payload(row)
    finally:
        _execution_lease.reset(execution_context)
        with suppress(LeaseUnavailable):
            await lease.release()


async def recover_pending_directed_applications(settings: Settings, limit: int = 5) -> int:
    async with get_session_factory()() as session:
        ids = list((await session.scalars(select(DirectedSearchApplication.id).where(
            DirectedSearchApplication.status.in_(["queued", "running", "partial"]),
            or_(DirectedSearchApplication.next_retry_at.is_(None),
                DirectedSearchApplication.next_retry_at <= datetime.now(timezone.utc)),
        ).order_by(DirectedSearchApplication.created_at).limit(limit))).all())
    for application_id in ids:
        await run_application(application_id, settings)
    return len(ids)


async def _refresh_publishable_state(
    session: AsyncSession, item: MediaItem, *, allow_partial: bool = False
) -> None:
    """Re-evaluate series completeness after a directed-search replacement."""
    metadata = discovery._json_object(item.extra_meta)
    if item.media_type in {MediaType.tv, MediaType.anime}:
        try:
            expected = int(metadata.get("expected_episode_count") or 0)
        except (TypeError, ValueError):
            expected = 0
        available = await session.scalar(
            select(func.count(func.distinct(MediaFile.episode_id)))
            .join(MediaSource, MediaSource.media_file_id == MediaFile.id)
            .join(MediaEpisode, MediaEpisode.id == MediaFile.episode_id)
            .where(
                MediaFile.media_item_id == item.id,
                MediaFile.status.in_((ItemStatus.active, ItemStatus.unmatched)),
                MediaFile.episode_id.is_not(None),
                MediaEpisode.season_number > 0,
                MediaSource.status == SourceStatus.available,
                MediaSource.share_file_id.is_not(None),
            )
        )
        avail_cnt = int(available or 0)
        partial_allowed = bool(allow_partial or metadata.get("allow_partial_publish"))
        if allow_partial:
            metadata["allow_partial_publish"] = True
        metadata["available_episode_count"] = avail_cnt
        metadata["series_complete"] = expected <= 0 or avail_cnt >= expected
        metadata["publishable"] = (expected <= 0 or avail_cnt >= expected) or (
            partial_allowed and avail_cnt > 0
        )
        if partial_allowed and expected > 0 and avail_cnt < expected and item.tmdb_id:
            from internal.db.models import CatalogTarget, CatalogTargetStatus
            existing_target = await session.scalar(
                select(CatalogTarget).where(
                    CatalogTarget.media_type == item.media_type,
                    CatalogTarget.tmdb_id == item.tmdb_id,
                )
            )
            if existing_target is None:
                session.add(
                    CatalogTarget(
                        source="directed_partial",
                        media_type=item.media_type,
                        title=item.title,
                        year=item.year,
                        tmdb_id=item.tmdb_id,
                        matched_media_item_id=item.id,
                        status=CatalogTargetStatus.pending,
                        next_search_at=datetime.now(timezone.utc) + timedelta(hours=6),
                    )
                )
            elif existing_target.status in {CatalogTargetStatus.matched, CatalogTargetStatus.not_found}:
                existing_target.status = CatalogTargetStatus.pending
                existing_target.matched_media_item_id = item.id
                existing_target.next_search_at = datetime.now(timezone.utc) + timedelta(hours=6)
    else:
        metadata["publishable"] = True
    item.extra_meta = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
    await session.flush()




async def _prepare_item_metadata(session, row, job, results, settings):
    """Fetch provider data without keeping a database transaction or write lease."""
    from internal.discovery.tmdb import TMDBClient

    seasons = {discovery._episode_sort_key(key)[0] for result in results
               for key in discovery._json_object(result.episode_map)}
    if job.media_item_id:
        seasons.update((await session.scalars(select(MediaEpisode.season_number).where(
            MediaEpisode.media_item_id == job.media_item_id
        ))).all())
    await _checkpoint(session, row)
    details = await discovery._metadata(job, settings, session)
    if details is None:
        raise ValueError("媒体条目尚未选择")
    client = TMDBClient(settings)
    snapshot = {}
    is_tv_like = (
        job.media_type != MediaType.movie
        and (job.media_type != MediaType.documentary or bool(details.get("seasons")))
    )
    if client.configured and is_tv_like:
        for season in sorted(seasons):
            if season > 0:
                try:
                    snapshot[str(season)] = await client.season_details(job.tmdb_id, season)
                except httpx.HTTPStatusError as exc:
                    if exc.response is not None and exc.response.status_code == 404:
                        snapshot[str(season)] = {"episodes": []}
                    else:
                        raise
    prev_state = discovery._json_object(row.state)
    row.state = json.dumps(
        {
            "metadata": details,
            "seasons": snapshot,
            "allow_partial": bool(prev_state.get("allow_partial")),
        },
        ensure_ascii=False,
    )
    row.phase = "catalog"
    await _checkpoint(session, row)


async def _apply_item_catalog(session, row, job, results, settings, adapter, redis):
    from internal.catalog.quark_expand import ExpandResult, materialize_verified_share
    from internal.discovery.tmdb import apply_tmdb_details, hydrate_tmdb_metadata

    existing = await _existing_item(session, job)
    if existing is not None:
        job.media_item_id, job.mode = existing.id, "upgrade"
    old_ids = list((await session.scalars(select(MediaFile.id).where(
        MediaFile.media_item_id == job.media_item_id,
    ))).all()) if job.media_item_id else []
    await _checkpoint(session, row)
    async with _protect_files(old_ids, settings, redis) as leases:
        snapshot = discovery._json_object(row.state)
        details = snapshot["metadata"]
        item = await _existing_item(session, job)
        if item is None:
            item = MediaItem(media_type=job.media_type, title=job.title, year=job.year, tmdb_id=job.tmdb_id)
            session.add(item)
            await session.flush()
        else:
            job.media_item_id, job.mode = item.id, "upgrade"
        # Transition the reservation in the same transaction that publishes a new
        # identity, so later searches bind to the same existing-item key.
        target_active_key = f"item:{item.id}"
        if row.active_key != target_active_key:
            other_active = await session.scalar(select(DirectedSearchApplication.id).where(
                DirectedSearchApplication.active_key == target_active_key,
                DirectedSearchApplication.id != row.id,
            ).limit(1))
            if other_active is not None:
                raise ApplicationDeferred("该作品已有另一条进行中的应用，稍后自动重试")
            row.active_key = target_active_key
        apply_tmdb_details(item, details)
        allow_partial_app = bool(snapshot.get("allow_partial"))
        # 缺集先入库更新已有剧集时不得清空未重叠的既有正常分集，改为降低旧源优先级后交由物化去重按集融合。
        replacing = (
            job.mode == "upgrade"
            and job.media_item_id == item.id
            and not (allow_partial_app and job.media_type in {MediaType.tv, MediaType.anime})
        )
        replaced_files = list((await session.scalars(select(MediaFile).where(
            MediaFile.media_item_id == item.id
        ))).all()) if replacing else []
        replaced_file_ids = [file.id for file in replaced_files]
        for file in replaced_files:
            file.status = ItemStatus.invalid
        await session.flush()
        old_sources = []
        if not replacing:
            old_sources = (
                await session.execute(
                    select(MediaSource)
                    .join(MediaFile)
                    .where(MediaFile.media_item_id == item.id)
                )
            ).scalars().all()
            for old_source in old_sources:
                old_source.priority = max(100, old_source.priority)

        videos_by_result: dict[str, list[dict[str, Any]]] = {}
        if job.media_type == MediaType.movie:
            result = results[0]
            videos_by_result[result.id] = [
                {
                    "fid": result.share_file_id,
                    "parent_id": result.share_parent_id,
                    "file_name": result.filename,
                    "relative_path": result.relative_path or result.filename,
                    "size": result.file_size,
                }
            ]
        elif len(results) == 1:
            videos_by_result[results[0].id] = [
                {
                    "fid": value.get("fid"),
                    "parent_id": value.get("parent_id"),
                    "file_name": value.get("filename"),
                    "relative_path": value.get("relative_path")
                    or value.get("filename"),
                    "size": value.get("size"),
                }
                for value in discovery._json_object(results[0].episode_map).values()
            ]
        else:
            _coverage, assignments = discovery.combine_result_coverage(results)
            for key in sorted(assignments, key=discovery._episode_sort_key):
                result, value = assignments[key]
                videos_by_result.setdefault(result.id, []).append(
                    {
                        "fid": value.get("fid"),
                        "parent_id": value.get("parent_id"),
                        "file_name": value.get("filename"),
                        "relative_path": value.get("relative_path")
                        or value.get("filename"),
                        "size": value.get("size"),
                    }
                )

        for result in results:
            videos = videos_by_result.get(result.id) or []
            if not videos:
                continue
            representative = max(videos, key=adapter.video_quality_score)
            existing_source = next(
                (
                    row
                    for row in old_sources
                    if row.share_url == result.share_url
                    and row.share_file_id == representative.get("fid")
                ),
                None,
            )
            specs = discovery._json_object(result.parsed_specs)
            if existing_source:
                existing_source.priority = 0
                existing_source.status = SourceStatus.available
                placeholder = await session.get(
                    MediaFile, existing_source.media_file_id
                )
                assert placeholder is not None
                placeholder.filename = str(representative.get("file_name") or result.filename)
                placeholder.file_size = representative.get("size")
                placeholder.resolution = specs.get("resolution")
                placeholder.codec = specs.get("codec")
                placeholder.hdr_type = specs.get("hdr")
                continue
            placeholder = MediaFile(
                media_item_id=item.id,
                filename=str(representative.get("file_name") or result.filename),
                file_size=representative.get("size"),
                resolution=specs.get("resolution"),
                codec=specs.get("codec"),
                hdr_type=specs.get("hdr"),
            )
            session.add(placeholder)
            await session.flush()
            source = MediaSource(
                media_file_id=placeholder.id,
                provider="quark",
                source_channel=result.source_channel,
                share_url=result.share_url,
                share_id=result.share_id or discovery._share_id(result.share_url),
                share_file_id=str(representative.get("fid") or ""),
                share_parent_id=representative.get("parent_id"),
                priority=0,
                status=SourceStatus.available,
            )
            session.add(source)
            await session.flush()
            await materialize_verified_share(
                session, adapter, item, placeholder, source, videos, ExpandResult()
            )
        class SnapshotClient:
            async def season_details(self, tmdb_id, season):
                data = snapshot.get("seasons", {}).get(str(season))
                if data is None:
                    return {"episodes": []}
                return data

        await hydrate_tmdb_metadata(session, SnapshotClient(), item, details=details)
        await _refresh_publishable_state(
            session, item, allow_partial=bool(snapshot.get("allow_partial"))
        )
        job.media_item_id = item.id
        row.state = json.dumps({
            "media_item_id": item.id,
            "scope": "item",
            "old_file_ids": replaced_file_ids,
            "allow_partial": bool(snapshot.get("allow_partial")),
        })
        row.phase = "generate"
        for lease in leases:
            await lease.assert_owned()
        await _checkpoint(session, row)
