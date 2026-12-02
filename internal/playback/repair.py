"""Durable, episode-first repair after playback failures."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import httpx

from sqlalchemy import case, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from adapters.quark.base import Source
from adapters.quark.direct import DirectQuarkAdapter
from internal.catalog.coordination import catalog_transaction
from internal.catalog.quark_expand import episode_numbers
from internal.common.leases import RedisLease, LeaseLost, LeaseUnavailable
from internal.common.logging import get_logger, redact_text
from internal.db.base import get_session_factory
from internal.db.models import (
    CopyStatus, DirectedSearchJob, DirectedSearchJobStatus, DirectedSearchResult,
    ItemStatus, MediaEpisode, MediaFile, MediaItem, MediaSource, MediaType,
    PersonalCopy, PlaybackRepairJob, ResourceRejection, SearchIndexEntry,
    SourceStatus, TransferJob,
)
from internal.discovery.directed_application import _protect_files, ApplicationDeferred
from internal.discovery.directed_search import run_directed_search_job, _json_object
from internal.discovery.resource_matching import match_movie_video, series_video_matches
from internal.discovery.search_index import SearchCandidate, store_candidates
from internal.discovery.source_health import is_permanent_source_error
from internal.discovery.tmdb import TMDBClient, tmdb_media_type
from internal.emby.client import EmbyClient
from internal.incidents import record_incident, resolve_incident
from internal.monitoring import add_event
from internal.transfer.service import TransferService
from internal.discovery.media_quality import video_quality_rank, parse_specs
from internal.discovery.retry_policy import MAX_RESOURCE_FAILURES, resource_retry_delay

logger = get_logger("playback_repair")
MAX_REPAIR_ATTEMPTS = MAX_RESOURCE_FAILURES


def _now():
    return datetime.now(timezone.utc)


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


async def enqueue_playback_repair(media_file_id: str, reason: str, *, audit_title: bool = True,
                                  resource_only: bool = False) -> str | None:
    """Use a separate transaction so a broken playback request can still queue work."""
    async with get_session_factory()() as session:
        file = await session.get(MediaFile, media_file_id)
        if file is None or file.status != ItemStatus.active:
            return None
        now = _now()
        row = await session.scalar(select(PlaybackRepairJob).where(
            PlaybackRepairJob.media_file_id == media_file_id,
        ).with_for_update())
        created = False
        if row is None:
            row = PlaybackRepairJob(media_file_id=media_file_id, next_retry_at=now,
                                    phase="audit" if resource_only else "current",
                                    result=json.dumps({"audit_title": audit_title, "resource_only": resource_only}))
            try:
                async with session.begin_nested():
                    session.add(row)
                    await session.flush()
                    created = True
            except IntegrityError:
                row = await session.scalar(select(PlaybackRepairJob).where(
                    PlaybackRepairJob.media_file_id == media_file_id,
                ).with_for_update())
                if row is None:
                    return None
        if not created and row.status not in {"success", "stopped", "failed"}:
            if not resource_only:
                row.updated_at = now
            if not resource_only and _json_object(row.result).get("resource_only"):
                row.phase, row.search_job_id = "current", None
                row.attempts = 0
                row.result = json.dumps({"audit_title": True})
                if row.status != "running":
                    row.status, row.next_retry_at = "queued", now
            await session.commit()
            return row.id
        elif not created:
            if row.status in {"stopped", "failed"} and resource_only:
                return row.id  # A scheduled check must not restart an exhausted job.
            row.status, row.phase = "queued", "audit" if resource_only else "current"
            row.search_job_id, row.staged_file_id, row.run_owner = None, None, None
            row.attempts, row.result, row.next_retry_at = 0, json.dumps({"audit_title": audit_title, "resource_only": resource_only}), now
        row.error = redact_text(reason)[:1000]
        row.updated_at = now
        await add_event(session, level="warning", module="playback", event_type="playback.repair_queued",
                        message="巡检发现失效资源，已安排自动补源" if resource_only else "播放失败，已安排优先修复当前集，再排查整部作品",
                        detail={"media_file_id": media_file_id, "repair_job_id": row.id})
        await record_incident(session, kind="playback_repair", dedup_key=f"playback_repair:{media_file_id}",
                              title="播放资源自动修复", message="正在排队，自动寻找有效来源" if resource_only else "正在排队，优先处理当前播放入口",
                              fingerprint=row.id + ":" + now.isoformat(),
                              context={"media_file_id": media_file_id, "repair_job_id": row.id},
                              action_path="/incidents")
        await session.commit()
        return row.id


async def queue_failed_playback(media_file_id: str, reason: str) -> None:
    try:
        await enqueue_playback_repair(media_file_id, reason)
    except Exception:
        logger.exception("Could not queue playback repair media_file_id=%s", media_file_id)


async def next_repair_id(session, *, exclude_ids=()) -> str | None:
    return await session.scalar(select(PlaybackRepairJob.id).where(
        PlaybackRepairJob.status.in_(["queued", "retry", "running"]),
        PlaybackRepairJob.next_retry_at <= _now(),
        PlaybackRepairJob.id.notin_(exclude_ids),
    ).order_by(case((PlaybackRepairJob.phase == "current", 0), else_=1),
               case((PlaybackRepairJob.phase == "current", PlaybackRepairJob.updated_at)).desc().nulls_last(),
               PlaybackRepairJob.created_at).limit(1))


async def _stop_repair(session, row):
    row.status = "stopped"
    row.error = "自动修复已停止：连续失败达到上限，重新播放可发起新一轮。最近原因：" + (row.error or "资源仍不可用")[:800]
    await record_incident(
        session,
        kind="playback_repair",
        dedup_key=f"playback_repair:{row.media_file_id}",
        title="播放自动修复已停止",
        message=row.error,
        fingerprint=f"{row.id}:{row.phase}:stopped:{row.attempts}",
        context={
            "media_file_id": row.media_file_id,
            "phase": row.phase,
            "attempts": row.attempts,
            "status": "stopped",
            "max_failures": MAX_RESOURCE_FAILURES,
        },
        action_path="/incidents",
    )


async def stop_exhausted_repairs(session) -> int:
    """Retire legacy retry storms at startup, without touching owned active work."""
    rows = (
        await session.scalars(
            select(PlaybackRepairJob)
            .where(
                PlaybackRepairJob.status == "retry",
                PlaybackRepairJob.attempts >= MAX_RESOURCE_FAILURES,
            )
            .with_for_update(skip_locked=True)
        )
    ).all()
    for row in rows:
        row.run_owner = None
        await _stop_repair(session, row)
    return len(rows)


async def _verify_playback_response(settings, media_file_id):
    """Confirm the repaired entry returns video through the actual API route."""
    bases = [settings.public_api_base.rstrip("/")]
    parsed = urlparse(bases[0])
    if parsed.hostname in {"localhost", "127.0.0.1"}:
        bases.append("http://streamweave-api:8080")
    follow_redirects = settings.playback_mode != "redirect"
    last_connect_error: Exception | None = None
    for index, base in enumerate(bases):
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=follow_redirects) as client:
                async with client.stream(
                    "GET",
                    base + "/api/v1/play/" + media_file_id,
                    params={"token": settings.play_token},
                    headers={"Range": "bytes=0-4095"},
                ) as response:
                    if not follow_redirects and response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location") or ""
                        if urlparse(location).scheme in {"http", "https"}:
                            return
                        raise RuntimeError("播放接口返回了无效的重定向地址，继续排查")
                    if response.status_code not in {200, 206}:
                        raise RuntimeError(f"视频副本已验证，但播放接口仍返回 HTTP {response.status_code}，继续排查")
                    received = 0
                    async for chunk in response.aiter_bytes():
                        received += len(chunk)
                        if received >= 1024:
                            return
                    raise RuntimeError("播放接口没有返回足够的视频数据，继续排查")
        except httpx.ConnectError as exc:
            last_connect_error = exc
            if index + 1 < len(bases):
                continue
            raise
    if last_connect_error is not None:
        raise last_connect_error


async def _checkpoint(session, row, lease):
    await lease.assert_owned()
    with session.no_autoflush:
        changed = await session.execute(update(PlaybackRepairJob).where(
            PlaybackRepairJob.id == row.id, PlaybackRepairJob.run_owner == lease.token,
        ).values(updated_at=_now()).execution_options(synchronize_session=False))
    if changed.rowcount != 1:
        await session.rollback()
        raise LeaseLost("Playback repair ownership changed")
    await session.commit()


async def _search_results(session, row, file, item, settings, lease):
    scope = "episode" if row.phase == "current" and file.episode_id else "item"
    job = await session.get(DirectedSearchJob, row.search_job_id) if row.search_job_id else None
    if job is None or job.scope != scope or _utc(job.expires_at) <= _now():
        job = DirectedSearchJob(title=item.title, year=item.year, media_type=item.media_type,
                                media_item_id=item.id, tmdb_id=item.tmdb_id, mode="repair", scope=scope,
                                target_episode_id=file.episode_id if scope == "episode" else None,
                                expires_at=_now() + timedelta(hours=24))
        session.add(job)
        await session.flush()
        row.search_job_id = job.id
        await _checkpoint(session, row, lease)
    await session.commit()
    if job.status in {DirectedSearchJobStatus.queued, DirectedSearchJobStatus.interrupted}:
        async with asyncio.timeout(180):
            await run_directed_search_job(job.id, settings)
    await session.refresh(job)
    if job.status == DirectedSearchJobStatus.running:
        raise ApplicationDeferred("定向资源搜索仍在运行")
    results = list((await session.scalars(select(DirectedSearchResult).where(
        DirectedSearchResult.job_id == job.id,
    ).order_by(DirectedSearchResult.semantic_score.desc(), DirectedSearchResult.file_size.desc()))).all())
    if not results:
        row.search_job_id = None
        await _checkpoint(session, row, lease)
        raise RuntimeError("尚未找到身份正确的可用资源，将自动重试")
    episode = await session.get(MediaEpisode, file.episode_id) if file.episode_id else None
    return sorted(results, key=lambda result: (video_quality_rank(
        _video_for(result, episode) or
        {"filename": result.filename, "relative_path": result.relative_path, "size": result.file_size}
    ), result.semantic_score), reverse=True)


def _video_for(result, episode):
    if episode is None:
        return {"fid": result.share_file_id, "parent_id": result.share_parent_id,
                "file_name": result.filename, "relative_path": result.relative_path or result.filename,
                "size": result.file_size}
    value = _json_object(result.episode_map).get(f"{episode.season_number}x{episode.episode_number}")
    return {**value, "file_name": value.get("filename")} if value else None


def _tmdb_kind_for(item, episode):
    if episode is not None or item.media_type in {MediaType.tv, MediaType.anime}:
        return "tv"
    return tmdb_media_type(item.media_type)


def _matches(item, details, context, video, episode):
    if item.media_type in {MediaType.tv, MediaType.anime} or episode is not None:
        return episode is not None and series_video_matches(
            details, fallback_title=item.title, fallback_year=item.year,
            candidate_context=context, video=video, season=episode.season_number,
        ) and episode_numbers(video.get("relative_path") or video.get("file_name") or "", 0) == (
            episode.season_number, episode.episode_number,
        )
    return match_movie_video(details, fallback_title=item.title, fallback_year=item.year,
                             candidate_context=context, video=video) is not None


async def _repair_current(session, row, file, item, settings, redis, lease):
    service = TransferService(session, redis=redis, settings=settings)
    identity = (item.tmdb_id, item.media_type, item.year)
    episode = await session.get(MediaEpisode, file.episode_id) if file.episode_id else None
    details = await TMDBClient(settings).details(_tmdb_kind_for(item, episode), item.tmdb_id)
    existing = await service.get_ready_copy(file.id, verify=True)
    existing_context = await session.scalar(select(SearchIndexEntry.raw_title).join(
        MediaSource, MediaSource.share_url == SearchIndexEntry.share_url,
    ).where(MediaSource.id == existing.source_id)) if existing else None
    existing_video = {"file_name": file.filename}
    if episode is not None:
        existing_video["relative_path"] = f"Season {episode.season_number}/{file.filename}"
    if existing and _matches(item, details, existing_context or item.title,
                             existing_video, episode):
        validation = await service.adapter.validate_personal_file(None, existing.quark_file_id, filename=file.filename)
        if validation.status == "valid":
            await service.adapter.get_playback_url(None, existing.quark_file_id)
            existing.fingerprint = f"{file.id}:repair:{row.id}:{row.attempts}"
            if redis is not None:
                await redis.delete("playurl:" + file.id)
            if row.error and "Emby" in row.error and EmbyClient(settings).enabled and file.logical_path:
                refresh = await EmbyClient(settings).refresh_stream_info(file.logical_path, item.title)
                if not refresh.get("ok"):
                    raise ApplicationDeferred("资源已修复，等待 Emby 更新码流信息重试")
            await _checkpoint(session, row, lease)
            return {"current_repaired": True, "method": "refreshed_existing_copy"}
        if validation.status == "unknown":
            raise RuntimeError("暂时无法验证现有副本，保留资源并重试：" + redact_text(validation.message or "未知原因"))
    staged = await session.get(MediaFile, row.staged_file_id) if row.staged_file_id else None
    state = _json_object(row.result)
    if staged is not None and state.get("staged_tmdb_id") != item.tmdb_id:
        row.staged_file_id, row.search_job_id = None, None
        await _checkpoint(session, row, lease)
        raise RuntimeError("媒体身份已变更，重新查找正确资源")
    if staged is None:
        results = await _search_results(session, row, file, item, settings, lease)
        rejected = set((await session.scalars(select(ResourceRejection.share_url).where(
            ResourceRejection.media_type == item.media_type, ResourceRejection.tmdb_id == item.tmdb_id,
        ))).all())
        rejected.update(state.get("failed_repair_urls") or [])
        selected = next(((result, video) for result in results
                         if result.share_url not in rejected
                         and (video := _video_for(result, episode))
                         and _matches(item, details, result.candidate_title, video, episode)), None)
        if selected is None:
            row.search_job_id = None
            await _checkpoint(session, row, lease)
            raise RuntimeError("没有通过作品身份和当前集校验的替代资源")
        result, video = selected
        await session.commit()
        async with catalog_transaction(session):
            staged = MediaFile(media_item_id=item.id, episode_id=file.episode_id,
                               filename=video["file_name"], file_size=video.get("size"), status=ItemStatus.inactive)
            session.add(staged)
            await session.flush()
            session.add(MediaSource(media_file_id=staged.id, provider="quark", priority=0,
                                    status=SourceStatus.available, source_channel="auto-playback-repair",
                                    share_url=result.share_url, share_id=result.share_id,
                                    share_file_id=video["fid"], share_parent_id=video.get("parent_id")))
            await store_candidates(session, [SearchCandidate(title=result.candidate_title, share_url=result.share_url)])
            row.staged_file_id = staged.id
            state["staged_tmdb_id"] = item.tmdb_id
            state["staged_share_url"] = result.share_url
            row.result = json.dumps(state, ensure_ascii=False)
            await lease.assert_owned()
        await _checkpoint(session, row, lease)
    copy, _, error = await service.ensure_transferred(staged.id, wait=True, verify_existing=True)
    if copy is None:
        available = await session.scalar(select(MediaSource.id).where(
            MediaSource.media_file_id == staged.id, MediaSource.status == SourceStatus.available,
        ).limit(1))
        if not available:
            if state.get("staged_share_url"):
                failed_urls = list(dict.fromkeys([*(state.get("failed_repair_urls") or []), state["staged_share_url"]]))
                state["failed_repair_urls"] = failed_urls[-20:]
                row.result = json.dumps(state, ensure_ascii=False)
            row.staged_file_id, row.search_job_id = None, None
            await _checkpoint(session, row, lease)
        raise RuntimeError("当前集转存未完成：" + redact_text(error or "未知原因"))
    validation = await service.adapter.validate_personal_file(None, copy.quark_file_id, filename=staged.filename)
    if validation.status != "valid":
        if validation.status == "invalid" or row.attempts >= 2:
            copy.status = CopyStatus.missing
            copy.cleanup_pending = True
            if state.get("staged_share_url"):
                failed_urls = list(dict.fromkeys([*(state.get("failed_repair_urls") or []), state["staged_share_url"]]))
                state["failed_repair_urls"] = failed_urls[-20:]
                row.result = json.dumps(state, ensure_ascii=False)
            row.staged_file_id, row.search_job_id = None, None
            await _checkpoint(session, row, lease)
        raise RuntimeError("新资源尚未通过视频容器验证，保留原入口：" + redact_text(validation.message or "未知原因"))
    new_source = await session.get(MediaSource, copy.source_id)
    await session.commit()
    async with _protect_files([file.id], settings, redis):
        async with catalog_transaction(session):
            await session.refresh(file)
            await session.refresh(item)
            if (item.tmdb_id, item.media_type, item.year) != identity:
                raise RuntimeError("作品身份已变更，停止自动替换")
            if file.status != ItemStatus.active or file.media_item_id != item.id or file.episode_id != staged.episode_id:
                raise RuntimeError("原播放入口已改变，停止自动替换")
            old_sources = list((await session.scalars(select(MediaSource).where(
                MediaSource.media_file_id == file.id,
            ))).all())
            old_copies = list((await session.scalars(select(PersonalCopy).where(
                PersonalCopy.media_file_id == file.id, PersonalCopy.status == CopyStatus.ready,
            ))).all())
            for source in old_sources:
                source.status = SourceStatus.invalid
            for old_copy in old_copies:
                old_copy.status = CopyStatus.missing
                old_copy.cleanup_pending = True
            await lease.assert_owned()
            await session.flush()  # Release the one-ready-copy constraint before moving the replacement.
            file.filename, file.file_size = staged.filename, staged.file_size
            specs = parse_specs(staged.filename, size=staged.file_size)
            file.resolution, file.codec, file.hdr_type = specs["resolution"], specs["codec"], specs["hdr"]
            file.health_status, file.health_detail, file.health_checked_at = "unknown", None, None
            new_source.media_file_id = file.id
            copy.media_file_id, copy.fingerprint = file.id, file.id
            await session.execute(update(TransferJob).where(TransferJob.media_file_id == staged.id).values(media_file_id=file.id))
            await session.delete(staged)
            row.staged_file_id = None
            await lease.assert_owned()
        if redis is not None:
            await redis.delete("playurl:" + file.id)
    # Preserve the stable STRM and Emby identities. Mtime triggers a fresh probe.
    if file.logical_path:
        path = settings.media_library_path / file.logical_path
        if path.is_file():
            path.touch()
        refresh = await EmbyClient(settings).notify_media_updated([file.logical_path])
        if getattr(EmbyClient(settings), "enabled", False) and not refresh.get("ok"):
            raise ApplicationDeferred("资源已修复，等待 Emby 刷新重试")
        if getattr(EmbyClient(settings), "enabled", False):
            stream_refresh = await EmbyClient(settings).refresh_stream_info(file.logical_path, item.title)
            if not stream_refresh.get("ok"):
                raise ApplicationDeferred("资源已修复，等待 Emby 更新码流信息重试")
    return {"current_repaired": True, "method": "verified_replacement", "stable_file_id": file.id}


async def _audit_title(session, row, file, item, settings, lease):
    """Check each share once, then attach verified alternatives to affected episodes."""
    files = list((await session.scalars(select(MediaFile).where(
        MediaFile.media_item_id == item.id, MediaFile.status == ItemStatus.active,
    ).options(selectinload(MediaFile.sources), selectinload(MediaFile.episode)))).all())
    sample_episode = next((entry.episode for entry in files if entry.episode is not None), None)
    details = await TMDBClient(settings).details(_tmdb_kind_for(item, sample_episode), item.tmdb_id)
    urls = {source.share_url for entry in files for source in entry.sources
            if source.status == SourceStatus.available and source.provider == "quark" and source.share_url}
    adapter_sources = {source.share_url: Source(share_url=source.share_url, share_id=source.share_id,
                       share_password=source.share_password) for entry in files for source in entry.sources
                       if source.status == SourceStatus.available and source.share_url in urls}
    titles = dict((await session.execute(select(SearchIndexEntry.share_url, SearchIndexEntry.raw_title).where(
        SearchIndexEntry.share_url.in_(urls),
    ))).all())
    await session.commit()
    adapter = DirectQuarkAdapter(settings, authenticated=False)
    listings, unknown = {}, []
    semaphore = asyncio.Semaphore(4)

    async def inspect(url):
        async with semaphore:
            try:
                async with asyncio.timeout(60):
                    listings[url] = await adapter.list_share_video_files(adapter_sources[url], max_files=None)
            except Exception as exc:
                if is_permanent_source_error(exc):
                    check = await adapter.check_share_file(None, adapter_sources[url])
                    if not check.available and is_permanent_source_error(check.message):
                        listings[url] = []
                        return
                unknown.append(url)
    try:
        await asyncio.gather(*(inspect(url) for url in sorted(urls)))
    finally:
        await adapter.aclose()
    bad_sources, wrong_identity = set(), set()
    for entry in files:
        for source in entry.sources:
            if source.status != SourceStatus.available or source.share_url not in listings:
                continue
            video = next((v for v in listings[source.share_url] if v.get("fid") == source.share_file_id), None)
            if video is None:
                bad_sources.add(source.id)
            elif not _matches(item, details, titles.get(source.share_url) or "", video, entry.episode):
                if source.share_url not in titles:
                    unknown.append(source.share_url)  # No source heading is not proof of a wrong identity.
                    continue
                bad_sources.add(source.id)
                wrong_identity.add(source.id)
    affected = [entry for entry in files if not any(
        source.status == SourceStatus.available and source.id not in bad_sources
        for source in entry.sources
    ) or any(source.id in wrong_identity for source in entry.sources)]
    if bad_sources:
        async with catalog_transaction(session):
            await session.execute(update(MediaSource).where(MediaSource.id.in_(bad_sources)).values(status=SourceStatus.invalid))
            await lease.assert_owned()
    try:
        results = await _search_results(session, row, file, item, settings, lease) if affected else []
    except RuntimeError:
        results = []  # Persist the diagnosis and queue affected entries even when no replacement exists yet.
    rejected = set((await session.scalars(select(ResourceRejection.share_url).where(
        ResourceRejection.media_type == item.media_type, ResourceRejection.tmdb_id == item.tmdb_id,
    ))).all())
    await session.commit()
    changed, missing, queue_ids = 0, [], []
    async with catalog_transaction(session):
        for entry in files:
            for source in entry.sources:
                if source.id in bad_sources:
                    source.status = SourceStatus.invalid
            if entry not in affected:
                continue
            for result in sorted(results, key=lambda candidate: video_quality_rank(
                _video_for(candidate, entry.episode) or {}
            ), reverse=True):
                video = _video_for(result, entry.episode)
                if (result.share_url in rejected or not video
                        or not _matches(item, details, result.candidate_title, video, entry.episode)):
                    continue
                if any(s.share_url == result.share_url and s.share_file_id == video["fid"]
                       for s in entry.sources):
                    continue  # Never revive an earlier rejection.
                session.add(MediaSource(media_file_id=entry.id, provider="quark", priority=10,
                                        status=SourceStatus.available, source_channel="auto-playback-repair",
                                        share_url=result.share_url, share_id=result.share_id,
                                        share_file_id=video["fid"], share_parent_id=video.get("parent_id")))
                await store_candidates(session, [SearchCandidate(title=result.candidate_title, share_url=result.share_url)])
                changed += 1
                break
            if not any(s.status == SourceStatus.available for s in entry.sources) and not await session.scalar(
                select(MediaSource.id).where(MediaSource.media_file_id == entry.id, MediaSource.status == SourceStatus.available)
            ):
                missing.append(entry.id)
            if entry.id != file.id and not _json_object(row.result).get("resource_only"):
                queue_ids.append(entry.id)
        await lease.assert_owned()
    for file_id in queue_ids:
        await enqueue_playback_repair(file_id, "整部作品排查发现失效或错绑资源，优先验证并恢复此集", audit_title=False)
    return {"audited_files": len(files), "replacement_sources_added": changed,
            "missing_file_ids": missing, "unverified_shares": len(set(unknown)),
            "queued_episode_repairs": len(queue_ids)}


async def process_playback_repair(job_id, settings, redis):
    lease = RedisLease(redis, f"playback-repair:{job_id}", ttl=120,
                       allow_local=settings.app_env in {"test", "development"})
    if not await lease.acquire():
        return
    try:
        async with lease.keepalive(), get_session_factory()() as session:
            row = await session.get(PlaybackRepairJob, job_id)
            if row is None or row.status not in {"queued", "retry", "running"} or _utc(row.next_retry_at) > _now():
                return
            exhausted = row.attempts >= MAX_RESOURCE_FAILURES
            await lease.assert_owned()
            claimed = await session.execute(update(PlaybackRepairJob).where(
                PlaybackRepairJob.id == row.id, PlaybackRepairJob.run_owner == row.run_owner,
                PlaybackRepairJob.status == row.status, PlaybackRepairJob.next_retry_at <= _now(),
            ).values(run_owner=lease.token, status="running", attempts=PlaybackRepairJob.attempts + (0 if exhausted else 1),
                     next_retry_at=_now() + timedelta(minutes=5)).execution_options(synchronize_session=False))
            if claimed.rowcount != 1:
                await session.rollback()
                return
            await session.commit()
            await session.refresh(row)
            result = _json_object(row.result)
            try:
                if exhausted:
                    await _stop_repair(session, row)
                    await _checkpoint(session, row, lease)
                    return
                file = await session.get(MediaFile, row.media_file_id)
                item = await session.get(MediaItem, file.media_item_id) if file else None
                if file is None or item is None or not item.tmdb_id or file.status != ItemStatus.active:
                    row.status = "stopped"
                    row.error = "媒体身份缺失或入口已停用，等待人工核对"
                    await record_incident(
                        session,
                        kind="playback_repair",
                        dedup_key=f"playback_repair:{row.media_file_id}",
                        title="播放自动修复已停止（需人工核对）",
                        message=row.error,
                        fingerprint=f"{row.id}:terminal:{row.error}",
                        context={"media_file_id": row.media_file_id, "phase": row.phase, "attempts": row.attempts, "status": "stopped"},
                        action_path="/incidents",
                    )
                    await _checkpoint(session, row, lease)
                    return
                if row.phase == "current":
                    result.update(await _repair_current(session, row, file, item, settings, redis, lease))
                    await _verify_playback_response(settings, file.id)
                    row.phase, row.search_job_id = "audit" if result.get("audit_title", True) else "done", None
                    row.attempts = 0  # A productive phase gives the following audit its own budget.
                    row.status, row.error, row.next_retry_at = "queued" if row.phase == "audit" else "success", None, _now()
                    await add_event(session, level="info", module="playback", event_type="playback.current_repaired",
                                    message="当前播放入口已修复" + ("，开始排查整部作品" if row.phase == "audit" else ""),
                                    detail={"media_file_id": file.id, "repair_job_id": row.id})
                    if row.status == "success":
                        await resolve_incident(session, f"playback_repair:{file.id}")
                else:
                    result.update(await _audit_title(session, row, file, item, settings, lease))
                    # Playback failures can promote an in-flight background audit.
                    # Refresh before publishing its outcome so current-entry repair wins.
                    await session.refresh(row)
                    if row.phase == "current":
                        row.status, row.error, row.next_retry_at = "queued", None, _now()
                        await _checkpoint(session, row, lease)
                        return
                    row.result = json.dumps(result, ensure_ascii=False)
                    if result.get("missing_file_ids") or result.get("unverified_shares"):
                        row.search_job_id = None
                        await _checkpoint(session, row, lease)
                        raise RuntimeError("整部作品仍有待补源或待验证的资源" if result.get("resource_only") else "当前入口已恢复，整部作品仍有待修复或待验证资源")
                    row.status, row.error = "success", None
                    row.next_retry_at = _now() + timedelta(minutes=2)
                    await resolve_incident(session, f"playback_repair:{file.id}")
                row.result = json.dumps(result, ensure_ascii=False)
                await _checkpoint(session, row, lease)
            except Exception as exc:
                await session.rollback()
                await session.refresh(row)
                await lease.assert_owned()
                if result.get("resource_only") and row.phase == "current":
                    row.status, row.next_retry_at = "queued", _now()
                    await _checkpoint(session, row, lease)
                    return
                row.error = redact_text(str(exc))[:1000] or type(exc).__name__
                if row.attempts >= MAX_RESOURCE_FAILURES:
                    await _stop_repair(session, row)
                else:
                    row.status = "retry"
                    row.next_retry_at = _now() + resource_retry_delay(row.attempts)
                    await record_incident(
                        session,
                        kind="playback_repair",
                        dedup_key=f"playback_repair:{row.media_file_id}",
                        title="播放自动修复等待重试",
                        message=row.error,
                        fingerprint=f"{row.id}:{row.phase}:{row.attempts}:{row.error}",
                        context={
                            "media_file_id": row.media_file_id,
                            "phase": row.phase,
                            "attempts": row.attempts,
                            "next_retry_at": row.next_retry_at.isoformat(),
                        },
                        action_path="/incidents",
                    )
                await _checkpoint(session, row, lease)
                logger.warning("Playback repair deferred id=%s phase=%s reason=%s", row.id, row.phase, row.error)
    finally:
        with suppress(LeaseUnavailable):
            await lease.release()
