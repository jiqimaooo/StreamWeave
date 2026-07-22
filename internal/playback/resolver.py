"""Playback Resolver: token check → personal copy / transfer → 302."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from adapters.quark.factory import get_quark_adapter
from internal.common.logging import get_logger
from internal.config.settings import Settings, get_settings
from internal.db.models import (
    CopyStatus,
    ItemStatus,
    MediaFile,
    PlaybackLog,
    PlaybackStatus,
)
from internal.discovery.source_health import is_permanent_source_error
from internal.security.auth import verify_play_token
from internal.monitoring import add_event
from internal.transfer.service import TransferService

logger = get_logger(__name__)


@dataclass
class ResolveResult:
    status_code: int
    location: str | None = None
    detail: str | None = None
    retry_after: int | None = None
    transfer_job_id: str | None = None
    mode: str = "redirect"
    upstream_headers: dict[str, str] | None = None


class PlaybackResolver:
    def __init__(
        self,
        session: AsyncSession,
        redis=None,
        settings: Settings | None = None,
    ):
        self.session = session
        self.redis = redis
        self.settings = settings or get_settings()
        self.transfer = TransferService(session, redis=redis, settings=self.settings)
        self.adapter = get_quark_adapter(self.settings)

    async def resolve(
        self,
        media_file_id: str,
        token: str | None,
        client_ip: str | None = None,
    ) -> ResolveResult:
        if not verify_play_token(token):
            await self._log(media_file_id, None, PlaybackStatus.failed, client_ip, "invalid token")
            return ResolveResult(status_code=401, detail="Invalid play token")

        result = await self.session.execute(
            select(MediaFile)
            .options(selectinload(MediaFile.sources), selectinload(MediaFile.media_item))
            .where(MediaFile.id == media_file_id)
        )
        media_file = result.scalar_one_or_none()
        if not media_file:
            await self._log(media_file_id, None, PlaybackStatus.failed, client_ip, "not found")
            return ResolveResult(status_code=404, detail="Media file not found")

        if media_file.status == ItemStatus.invalid:
            await self._log(media_file_id, None, PlaybackStatus.failed, client_ip, "invalid resource")
            return ResolveResult(status_code=410, detail="Resource marked invalid")

        # Cache play URL briefly
        cache_key = f"playurl:{media_file_id}"
        if self.redis is not None and self.settings.playback_mode == "redirect":
            try:
                cached = await self.redis.get(cache_key)
                if cached:
                    url = cached.decode() if isinstance(cached, bytes) else cached
                    await self._log(
                        media_file_id, None, PlaybackStatus.redirect, client_ip, "cache hit"
                    )
                    return ResolveResult(status_code=302, location=url, mode="redirect")
            except Exception:  # noqa: BLE001
                pass

        copy, job, err = await self.transfer.ensure_transferred(media_file_id, wait=True)
        job_id = job.id if job else None

        if err == "transfer_in_progress_timeout" or err == "transfer_in_progress":
            await self._log(media_file_id, job_id, PlaybackStatus.timeout, client_ip, err)
            return ResolveResult(
                status_code=503,
                detail="Transfer still in progress",
                retry_after=int(self.settings.transfer_poll_interval * 5),
            )

        if not copy:
            await self._log(
                media_file_id, job_id, PlaybackStatus.failed, client_ip, err or "no copy"
            )
            return ResolveResult(
                status_code=502,
                detail=err or "Transfer failed for all sources",
            )

        try:
            play = await self.adapter.get_playback_url(None, copy.quark_file_id)
        except Exception as exc:  # noqa: BLE001
            if is_permanent_source_error(exc):
                copy.status = CopyStatus.missing
                await self.session.flush()
                replacement, retry_job, retry_error = await self.transfer.ensure_transferred(
                    media_file_id, wait=True
                )
                if replacement:
                    try:
                        play = await self.adapter.get_playback_url(
                            None, replacement.quark_file_id
                        )
                        copy = replacement
                        job_id = retry_job.id if retry_job else job_id
                    except Exception as retry_exc:  # noqa: BLE001
                        exc = retry_exc
                else:
                    exc = RuntimeError(retry_error or str(exc))
            if "play" in locals():
                pass
            else:
                logger.exception("get_playback_url failed")
                await self._log(media_file_id, job_id, PlaybackStatus.failed, client_ip, str(exc))
                return ResolveResult(status_code=502, detail="Failed to get playback URL")

        copy.last_played_at = datetime.now(timezone.utc)
        await self.session.flush()

        if self.redis is not None and self.settings.playback_mode == "redirect":
            try:
                await self.redis.setex(
                    cache_key, self.settings.play_url_cache_ttl, play.url
                )
            except Exception:  # noqa: BLE001
                pass

        await self._log(media_file_id, job_id, PlaybackStatus.redirect, client_ip, "ok")
        # Do not log full play URL query params
        logger.info(
            "Playback redirect media_file_id=%s status=302",
            media_file_id,
        )
        return ResolveResult(
            status_code=302,
            location=play.url,
            transfer_job_id=job_id,
            mode=self.settings.playback_mode,
            upstream_headers=play.headers,
        )

    async def _log(
        self,
        media_file_id: str,
        job_id: str | None,
        status: PlaybackStatus,
        client_ip: str | None,
        message: str | None,
    ) -> None:
        self.session.add(
            PlaybackLog(
                media_file_id=media_file_id,
                transfer_job_id=job_id,
                status=status,
                client_ip=client_ip,
                message=message,
            )
        )
        if status in {PlaybackStatus.failed, PlaybackStatus.timeout}:
            await add_event(
                self.session,
                level="error" if status == PlaybackStatus.failed else "warning",
                module="playback",
                event_type=f"playback.{status.value}",
                message=message or status.value,
                detail={"media_file_id": media_file_id, "transfer_job_id": job_id},
            )
        await self.session.flush()
