"""Transfer job orchestration with Redis lock and source failover."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from adapters.quark.base import QuarkTransferAdapter, Source
from adapters.quark.factory import get_quark_adapter
from internal.common.logging import get_logger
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
        self.lock = TransferLock(redis)
        self.failures = FailureRegistry(self.settings)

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
        )
        copy = result.scalars().first()
        if not copy:
            return None
        if not verify:
            return copy
        personal = await self.adapter.get_personal_file(None, copy.quark_file_id)
        if not personal.exists:
            copy.status = CopyStatus.missing
            await self.session.flush()
            return None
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
        existing = await self.get_ready_copy(
            media_file_id,
            verify=verify_existing,
        )
        if existing:
            self.failures.resolve("resource", f"media_file:{media_file_id}")
            return existing, None, None

        acquired = await self.lock.acquire(media_file_id, ttl=self.settings.transfer_wait_timeout + 30)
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
            # Double-check after lock
            existing = await self.get_ready_copy(
                media_file_id,
                verify=verify_existing,
            )
            if existing:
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
                return copy, job, None
            return None, job, job.error_message or "transfer_failed"
        finally:
            await self.lock.release(media_file_id)

    async def _wait_for_copy(
        self,
        media_file_id: str,
        *,
        verify_existing: bool = True,
    ) -> PersonalCopy | None:
        deadline = asyncio.get_event_loop().time() + self.settings.transfer_wait_timeout
        while asyncio.get_event_loop().time() < deadline:
            copy = await self.get_ready_copy(
                media_file_id,
                verify=verify_existing,
            )
            if copy:
                return copy
            await asyncio.sleep(self.settings.transfer_poll_interval)
            await self.session.rollback()  # refresh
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

        last_error = "no_available_source"
        for source in sources:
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
                tx = await self.adapter.transfer(None, src, target_folder)
                job.external_transfer_id = tx.transfer_id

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
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc)
                await self._invalidate_source_if_confirmed(source, src, exc)
                logger.exception(
                    "Transfer attempt failed media_file_id=%s source_id=%s",
                    media_file_id,
                    source.id,
                )

        job.status = JobStatus.failed
        job.error_code = "all_sources_failed"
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
        try:
            checked = await self.adapter.check_share_file(None, adapter_source)
        except Exception:
            return False
        if checked.available or not is_permanent_source_error(checked.message):
            return False
        source.status = SourceStatus.invalid
        if source.share_url:
            await mark_index_invalid(
                self.session, {source.share_url}, str(checked.message or error)
            )
        await self.session.flush()
        logger.warning(
            "Confirmed expired source media_file_id=%s source_id=%s",
            source.media_file_id,
            source.id,
        )
        return True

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
