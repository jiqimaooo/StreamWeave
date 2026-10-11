"""Transfer job orchestration with Redis lock and source failover."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from adapters.quark.base import MediaValidation, QuarkTransferAdapter, Source
from adapters.quark.factory import get_quark_adapter
from internal.common.logging import get_logger, redact_text
from internal.common.leases import LeaseUnavailable
from internal.config.settings import Settings, get_settings
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    CopyStatus,
    JobStatus,
    MediaFile,
    MediaSource,
    PersonalCopy,
    SourceStatus,
    TransferJob,
)
from internal.discovery.search_index import mark_index_invalid
from internal.discovery.source_health import is_permanent_source_error
from internal.failures.registry import FailureRegistry
from internal.monitoring import wake_task_soon
from internal.transfer.locks import TransferLock

logger = get_logger(__name__)


class TransferService:
    def __init__(
        self,
        session: AsyncSession,
        redis=None,
        adapter: QuarkTransferAdapter | None = None,
        settings: Settings | None = None,
    ):
        self.session = session
        self.settings = settings or get_settings()
        self.adapter = adapter or get_quark_adapter(self.settings)
        self.lock = TransferLock(redis, allow_local=self.settings.app_env in {"development", "test"})
        self.failures = FailureRegistry(self.settings)
        self._active_job_id: str | None = None

    async def get_ready_copy(
        self,
        media_file_id: str,
        *,
        verify: bool = True,
    ) -> PersonalCopy | None:
        result = await self.session.execute(
            select(PersonalCopy)
            .where(
                PersonalCopy.media_file_id == media_file_id,
                PersonalCopy.status == CopyStatus.ready,
            )
            .order_by(PersonalCopy.created_at.desc())
            .execution_options(populate_existing=True)
        )
        copy = result.scalars().first()
        if not copy:
            return None
        if not verify:
            return copy
        await self.session.commit()
        personal = await self.adapter.get_personal_file(None, copy.quark_file_id)
        if not personal.exists:
            copy.status = CopyStatus.missing
            await self.session.flush()
            return None
        media_file = await self.session.get(MediaFile, media_file_id)
        await self.session.commit()
        try:
            validation = await self.adapter.validate_personal_file(
                None,
                copy.quark_file_id,
                filename=media_file.filename if media_file else personal.name,
            )
        except Exception as exc:  # noqa: BLE001
            # A validator/API failure is not proof that the source is bad.
            validation = MediaValidation("unknown", f"文件头校验异常：{type(exc).__name__}")
        if validation.status == "invalid":
            copy.status = CopyStatus.missing
            source = (
                await self.session.get(MediaSource, copy.source_id)
                if copy.source_id
                else None
            )
            if source is not None:
                await self._mark_source_invalid(source, validation.message)
            await self.session.flush()
            logger.warning(
                "Rejected invalid personal media file media_file_id=%s reason=%s",
                media_file_id,
                validation.message,
            )
            return None
        # This is deliberately an in-memory annotation rather than persisted
        # media metadata.  It describes how the proxy must serve one known,
        # recoverable container prefix for this request; the original Quark
        # object is never changed.
        copy._streamweave_prefix_bytes = validation.prefix_bytes
        copy.last_verified_at = datetime.now(timezone.utc)
        self.failures.resolve("resource", f"media_file:{media_file_id}")
        await self.session.flush()
        return copy

    async def ensure_transferred(
        self,
        media_file_id: str,
        *,
        wait: bool = True,
        verify_existing: bool = True,
    ) -> tuple[PersonalCopy | None, TransferJob | None, str | None]:
        """Ensure personal copy exists. Returns (copy, job, error)."""
        try:
            acquired = await self.lock.acquire(media_file_id, ttl=120)
        except LeaseUnavailable:
            return None, None, "coordination_unavailable"
        if not acquired:
            # Another worker is transferring — wait for copy
            if wait:
                copy = await self._wait_for_copy(
                    media_file_id,
                    verify_existing=verify_existing,
                )
                if copy:
                    return copy, None, None
                return None, None, "transfer_in_progress_timeout"
            return None, None, "transfer_in_progress"

        try:
            async with self.lock.keepalive(media_file_id):
                # Double-check after lock
                existing = await self.get_ready_copy(
                    media_file_id,
                    verify=verify_existing,
                )
                if existing:
                    await self.session.commit()
                    return existing, None, None

                job = await self._run_transfer_with_failover(media_file_id)
                # The HTTP request dependency normally commits after the response.
                # Keep the distributed lock until the copy/job is committed so a
                # concurrent Range request can see the ready copy before acquiring
                # the lock and starting another transfer.
                try:
                    await self.session.commit()
                except IntegrityError:
                    await self.session.rollback()
                    existing = await self.get_ready_copy(
                        media_file_id,
                        verify=verify_existing,
                    )
                    if existing:
                        logger.warning(
                            "Ready copy already committed media_file_id=%s; reusing it",
                            media_file_id,
                        )
                        return existing, None, None
                    raise
                if job.status == JobStatus.success and job.target_file_id:
                    copy = await self.get_ready_copy(
                        media_file_id,
                        verify=verify_existing,
                    )
                    await self.session.commit()
                    return copy, job, None
                return None, job, job.error_message or "transfer_failed"
        except LeaseUnavailable:
            await self.session.rollback()
            if self._active_job_id:
                interrupted = await self.session.get(TransferJob, self._active_job_id)
                if interrupted and interrupted.status == JobStatus.running:
                    interrupted.status = JobStatus.failed
                    interrupted.error_code = "coordination_unavailable"
                    interrupted.error_message = "Transfer lease lost; retry required"
                    interrupted.completed_at = datetime.now(timezone.utc)
                    await self.session.commit()
            return None, None, "coordination_unavailable"
        finally:
            with suppress(LeaseUnavailable):
                await self.lock.release(media_file_id)

    async def _wait_for_copy(
        self,
        media_file_id: str,
        *,
        verify_existing: bool = True,
    ) -> PersonalCopy | None:
        deadline = asyncio.get_event_loop().time() + self.settings.transfer_wait_timeout
        while asyncio.get_event_loop().time() < deadline:
            await self.session.commit()
            if not await self.lock.is_locked(media_file_id):
                copy, _, error = await self.ensure_transferred(
                    media_file_id, wait=False, verify_existing=verify_existing,
                )
                if copy is not None:
                    return copy
                if error == "coordination_unavailable":
                    return None
            await asyncio.sleep(self.settings.transfer_poll_interval)
        return None

    async def _run_transfer_with_failover(self, media_file_id: str) -> TransferJob:
        result = await self.session.execute(
            select(MediaFile)
            .options(selectinload(MediaFile.sources), selectinload(MediaFile.media_item))
            .where(MediaFile.id == media_file_id)
        )
        media_file = result.scalar_one()
        sources = sorted(
            [s for s in media_file.sources if s.status == SourceStatus.available],
            key=lambda s: s.priority,
        )
        if not sources:
            # try all non-invalid for demo edge cases
            sources = sorted(media_file.sources, key=lambda s: s.priority)
            sources = [s for s in sources if s.status != SourceStatus.invalid]

        job = TransferJob(
            media_file_id=media_file_id,
            status=JobStatus.running,
            started_at=datetime.now(timezone.utc),
        )
        self.session.add(job)
        await self.session.flush()

        self._active_job_id = job.id
        last_error = "no_available_source"
        for source in sources:
            if source.status == SourceStatus.invalid:
                continue
            job.source_id = source.id
            job.retry_count += 1
            await self.session.flush()
            try:
                target_folder = self._target_folder(media_file)
                src = Source(
                    share_url=source.share_url,
                    share_id=source.share_id,
                    share_file_id=source.share_file_id,
                    share_parent_id=source.share_parent_id,
                    share_password=source.share_password,
                    provider=source.provider,
                    media_file_id=media_file.id,
                    filename=media_file.filename,
                    fingerprint=media_file.id,
                )
                logger.info(
                    "Starting transfer media_file_id=%s source_id=%s priority=%s",
                    media_file_id,
                    source.id,
                    source.priority,
                )
                await self.lock.assert_owned(media_file_id)
                await self.session.commit()
                tx = await self.adapter.transfer(None, src, target_folder)
                await self.lock.assert_owned(media_file_id)
                job.external_transfer_id = tx.transfer_id
                await self.session.commit()

                # Poll if pending/running
                status = tx.status
                target_file_id = tx.target_file_id
                target_path = tx.target_path
                if status in ("pending", "running"):
                    status, target_file_id, target_path, err = await self._poll_transfer(
                        tx.transfer_id
                    )
                    if err:
                        last_error = err
                        await self._invalidate_source_if_confirmed(source, src, err)
                        continue

                if status == "success" and target_file_id:
                    validation = await self._validate_personal_file(
                        target_file_id,
                        media_file.filename,
                    )
                    if validation.status == "invalid":
                        last_error = (
                            "invalid_media_header: "
                            f"{validation.message or '视频文件头校验失败'}"
                        )
                        await self._mark_source_invalid(source, last_error)
                        logger.warning(
                            "Rejected transferred media file media_file_id=%s source_id=%s reason=%s",
                            media_file_id,
                            source.id,
                            validation.message,
                        )
                        # This is a personal cache copy created by this
                        # transfer, not the user's original share.  Remove it
                        # when the provider supports deletion; a failure here
                        # must not hide the source diagnosis or block failover.
                        await self.session.commit()
                        try:
                            await self.adapter.delete_personal_file(None, target_file_id)
                        except Exception:  # noqa: BLE001
                            logger.warning(
                                "Could not remove rejected personal copy file_id=%s",
                                target_file_id,
                            )
                        continue
                    await self.lock.assert_owned(media_file_id)
                    job.status = JobStatus.success
                    job.target_file_id = target_file_id
                    job.target_path = target_path
                    job.completed_at = datetime.now(timezone.utc)
                    job.error_message = None
                    job.error_code = None
                    ready_result = await self.session.execute(
                        select(PersonalCopy).where(
                            PersonalCopy.media_file_id == media_file_id,
                            PersonalCopy.status == CopyStatus.ready,
                        )
                    )
                    copy = ready_result.scalars().first()
                    if copy is None:
                        copy = PersonalCopy(
                            media_file_id=media_file_id,
                            source_id=source.id,
                            quark_file_id=target_file_id,
                            quark_path=target_path,
                            fingerprint=media_file.id,
                            file_size=media_file.file_size,
                            status=CopyStatus.ready,
                            last_verified_at=datetime.now(timezone.utc),
                        )
                        self.session.add(copy)
                    await self.session.flush()
                    self.failures.resolve("resource", f"media_file:{media_file_id}")
                    return job

                last_error = tx.message or f"source {source.id} failed"
                await self._invalidate_source_if_confirmed(source, src, last_error)
            except LeaseUnavailable:
                raise
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc)
                await self._invalidate_source_if_confirmed(source, src, exc)
                logger.exception(
                    "Transfer attempt failed media_file_id=%s source_id=%s",
                    media_file_id,
                    source.id,
                )

        await self.lock.assert_owned(media_file_id)
        job.status = JobStatus.failed
        job.error_code = "all_sources_failed"
        last_error = redact_text(last_error)
        job.error_message = last_error
        job.completed_at = datetime.now(timezone.utc)
        await self._queue_catalog_repair(media_file)
        title = media_file.media_item.title if media_file.media_item else media_file.filename
        self.failures.record(
            "resource",
            f"media_file:{media_file_id}",
            title,
            last_error,
            detail={"media_file_id": media_file_id, "transfer_job_id": job.id},
        )
        await self.session.flush()
        return job

    async def _invalidate_source_if_confirmed(
        self, source: MediaSource, adapter_source: Source, error: object
    ) -> bool:
        """Confirm explicit expiry twice; timeouts and account errors stay retryable."""
        if not is_permanent_source_error(error):
            return False
        await self.session.commit()
        try:
            checked = await self.adapter.check_share_file(None, adapter_source)
        except Exception:
            return False
        if checked.available or not is_permanent_source_error(checked.message):
            return False
        whole_share = False
        if source.share_url or source.share_id:
            try:
                root = await self.adapter.check_share_file(None, Source(
                    share_url=source.share_url, share_id=source.share_id,
                    share_password=source.share_password, provider=source.provider,
                ))
                whole_share = not root.available and is_permanent_source_error(root.message)
            except Exception:
                pass
        await self._mark_source_invalid(source, str(checked.message or error), whole_share=whole_share)
        logger.warning(
            "Confirmed expired source media_file_id=%s source_id=%s",
            source.media_file_id,
            source.id,
        )
        return True

    async def _mark_source_invalid(self, source: MediaSource, reason: str, *, whole_share: bool = False) -> None:
        source.status = SourceStatus.invalid
        if whole_share:
            identity = (MediaSource.share_url == source.share_url if source.share_url else
                        MediaSource.share_id == source.share_id)
            await self.session.execute(update(MediaSource).where(
                MediaSource.provider == source.provider, identity,
                MediaSource.status != SourceStatus.invalid,
            ).values(status=SourceStatus.invalid).execution_options(synchronize_session="fetch"))
        if source.share_url:
            await mark_index_invalid(self.session, {source.share_url}, reason)
        await self.session.flush()

    async def _validate_personal_file(
        self,
        file_id: str,
        filename: str | None,
    ) -> MediaValidation:
        await self.session.commit()
        try:
            return await self.adapter.validate_personal_file(
                None,
                file_id,
                filename=filename,
            )
        except Exception as exc:  # noqa: BLE001
            return MediaValidation("unknown", f"文件头校验异常：{type(exc).__name__}")

    async def _queue_catalog_repair(self, media_file: MediaFile) -> None:
        item = media_file.media_item
        if item is None or not item.tmdb_id:
            return
        target = (
            await self.session.execute(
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
            self.session.add(target)
        target.status = CatalogTargetStatus.pending
        target.next_search_at = datetime.now(timezone.utc)
        target.matched_media_item_id = item.id
        await wake_task_soon(self.session, "catalog_supplement")
        await self.session.flush()
        logger.warning(
            "Queued source repair media_file_id=%s tmdb_id=%s",
            media_file.id,
            item.tmdb_id,
        )

    async def _poll_transfer(
        self, transfer_id: str
    ) -> tuple[str, str | None, str | None, str | None]:
        deadline = asyncio.get_event_loop().time() + self.settings.transfer_wait_timeout
        while asyncio.get_event_loop().time() < deadline:
            await self.session.commit()
            st = await self.adapter.get_transfer_status(None, transfer_id)
            if st.status == "success":
                return "success", st.target_file_id, st.target_path, None
            if st.status == "failed":
                return "failed", None, None, st.error_message or "transfer failed"
            await asyncio.sleep(self.settings.transfer_poll_interval)
        return "timeout", None, None, "transfer poll timeout"

    def _target_folder(self, media_file: MediaFile) -> str:
        root = self.settings.quark_cache_root.rstrip("/")
        item = media_file.media_item
        if item is None:
            return f"{root}/Temp"
        mt = item.media_type.value if item.media_type else "movie"
        folder_map = {
            "movie": "Movies",
            "tv": "TV Shows",
            "anime": "Anime",
            "documentary": "Documentary",
        }
        return f"{root}/{folder_map.get(mt, 'Temp')}"
