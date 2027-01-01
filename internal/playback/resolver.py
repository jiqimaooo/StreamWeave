"""Playback Resolver: token check → personal copy / transfer → 302."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import json
from datetime import datetime, timezone
from time import monotonic
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from adapters.quark.factory import get_quark_adapter
from internal.common.logging import format_exception_safe, get_logger, redact_text
from internal.config.settings import Settings, get_settings
from internal.db.models import (
    CopyStatus,
    ItemStatus,
    MediaFile,
    PlaybackLog,
    PlaybackStatus,
    PersonalCopy,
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
    prefix_bytes: int = 0
    quark_file_id: str | None = None


@dataclass
class _CachedPlaybackSession:
    location: str
    headers: dict[str, str]
    expires_at: float
    prefix_bytes: int = 0
    copy_version: tuple[str, ...] = ()
    quark_file_id: str | None = None


def _copy_version(copy: PersonalCopy) -> tuple[str, ...]:
    return (copy.id, copy.quark_file_id, copy.source_id or "", copy.fingerprint or "")


_RESOLVE_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, list[Any]]] = (
    WeakKeyDictionary()
)


@asynccontextmanager
async def _resolve_lock(media_file_id: str):
    """Per-key async lock with reference counting so locks with waiters are never evicted."""
    loop = asyncio.get_running_loop()
    bucket = _RESOLVE_LOCKS.setdefault(loop, {})
    entry = bucket.get(media_file_id)
    if entry is None:
        entry = [asyncio.Lock(), 0]
        bucket[media_file_id] = entry
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if entry[1] <= 0 and bucket.get(media_file_id) is entry:
            bucket.pop(media_file_id, None)


class PlaybackResolver:
    def __init__(
        self,
        session: AsyncSession,
        redis=None,
        settings: Settings | None = None,
        playback_cache: dict[str, _CachedPlaybackSession] | None = None,
    ):
        self.session = session
        self.redis = redis
        self.settings = settings or get_settings()
        self.transfer = TransferService(session, redis=redis, settings=self.settings)
        self.adapter = get_quark_adapter(self.settings)
        self.playback_cache = playback_cache

    def invalidate_playback_cache(
        self,
        media_file_id: str,
        *,
        quark_file_id: str | None = None,
        reset_auth: bool = False,
    ) -> None:
        cached_entry = (
            self.playback_cache.pop(media_file_id, None)
            if self.playback_cache is not None
            else None
        )
        resolved_file_id = quark_file_id
        if not resolved_file_id and cached_entry is not None:
            if cached_entry.quark_file_id:
                resolved_file_id = cached_entry.quark_file_id
            elif len(cached_entry.copy_version) > 1 and cached_entry.copy_version[1]:
                resolved_file_id = cached_entry.copy_version[1]
        invalidate_session = getattr(self.adapter, "invalidate_download_session", None)
        if callable(invalidate_session):
            try:
                invalidate_session(resolved_file_id, reset_auth=reset_auth)
            except TypeError:
                try:
                    invalidate_session(resolved_file_id)
                except TypeError:
                    invalidate_session()

    async def _touch_ready_copy(
        self,
        media_file_id: str,
        *,
        verify_remote: bool = True,
        cached_prefix_bytes: int = 0,
        expected_version: tuple[str, ...] | None = None,
    ) -> int | None:
        # A fresh session validates the remote file and stores any recoverable
        # prefix in the short-lived playback cache. Cache hits only re-check
        # local publication state: asking Quark for another download URL would
        # rotate its playback cookie and make the cached URL/header pair stale.
        copy = await self.transfer.get_ready_copy(
            media_file_id,
            verify=verify_remote,
        )
        if copy is None or (expected_version is not None and _copy_version(copy) != expected_version):
            stale_fid = (
                expected_version[1]
                if expected_version is not None and len(expected_version) > 1
                else (copy.quark_file_id if copy is not None else None)
            )
            self.invalidate_playback_cache(media_file_id, quark_file_id=stale_fid)
            if self.redis is not None:
                try:
                    await self.redis.delete(f"playurl:{media_file_id}")
                except Exception:  # noqa: BLE001
                    pass
            return None
        if not verify_remote:
            media_file = await self.session.get(MediaFile, media_file_id)
            if media_file is None or media_file.status == ItemStatus.invalid:
                self.invalidate_playback_cache(media_file_id, quark_file_id=copy.quark_file_id)
                return None
        copy.last_played_at = datetime.now(timezone.utc)
        await self.session.flush()
        if verify_remote:
            return max(0, int(getattr(copy, "_streamweave_prefix_bytes", 0) or 0))
        return max(0, int(cached_prefix_bytes or 0))

    async def _lookup_cached_proxy(self, media_file_id: str) -> ResolveResult | None:
        if self.playback_cache is None:
            return None
        now = monotonic()
        expired_keys = [
            key
            for key, entry in self.playback_cache.items()
            if entry.expires_at <= now
        ]
        for key in expired_keys:
            self.playback_cache.pop(key, None)
        cached = self.playback_cache.get(media_file_id)
        if cached is None:
            return None
        if self.settings.playback_mode != "proxy" and cached.prefix_bytes <= 0:
            return None
        cached_prefix_bytes = await self._touch_ready_copy(
            media_file_id,
            verify_remote=False,
            cached_prefix_bytes=cached.prefix_bytes,
            expected_version=cached.copy_version,
        )
        if cached_prefix_bytes is None:
            return None
        return ResolveResult(
            status_code=302,
            location=cached.location,
            mode="proxy",
            upstream_headers=dict(cached.headers),
            prefix_bytes=cached_prefix_bytes,
            quark_file_id=cached.quark_file_id
            or (cached.copy_version[1] if len(cached.copy_version) > 1 else None),
        )

    async def resolve(
        self,
        media_file_id: str,
        token: str | None,
        client_ip: str | None = None,
    ) -> ResolveResult:
        if not verify_play_token(token, media_file_id=media_file_id):
            return ResolveResult(status_code=401, detail="Invalid play token")

        fast_hit = await self._lookup_cached_proxy(media_file_id)
        if fast_hit is not None:
            return fast_hit

        async with _resolve_lock(media_file_id):
            locked_hit = await self._lookup_cached_proxy(media_file_id)
            if locked_hit is not None:
                return locked_hit
            return await self._resolve_uncached(media_file_id, client_ip=client_ip)

    async def _resolve_uncached(
        self,
        media_file_id: str,
        *,
        client_ip: str | None = None,
    ) -> ResolveResult:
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
                raw = await self.redis.get(cache_key)
                cached = json.loads(raw) if raw else None
                touched = await self._touch_ready_copy(
                    media_file_id,
                    verify_remote=False,
                    cached_prefix_bytes=int(cached.get("prefix_bytes") or 0),
                    expected_version=tuple(cached["copy_version"]),
                ) if isinstance(cached, dict) and "copy_version" in cached else None
                if touched is not None and touched == 0:
                    url = cached["url"]
                    await self._log(
                        media_file_id, None, PlaybackStatus.redirect, client_ip, "cache hit"
                    )
                    return ResolveResult(status_code=302, location=url, mode="redirect")
            except Exception:  # noqa: BLE001
                pass

        copy, job, err = await self.transfer.ensure_transferred(
            media_file_id,
            wait=True,
            verify_existing=True,
        )
        job_id = job.id if job else None

        if err == "transfer_in_progress_timeout" or err == "transfer_in_progress":
            await self._log(media_file_id, job_id, PlaybackStatus.timeout, client_ip, err)
            return ResolveResult(
                status_code=503,
                detail="Transfer still in progress",
                retry_after=max(1, int(self.settings.transfer_poll_interval * 5)),
            )

        if not copy:
            await self._log(
                media_file_id, job_id, PlaybackStatus.failed, client_ip, err or "no copy"
            )
            return ResolveResult(
                status_code=502,
                detail=err or "Transfer failed for all sources",
            )

        prefix_bytes = max(0, int(getattr(copy, "_streamweave_prefix_bytes", 0) or 0))
        effective_mode = "proxy" if prefix_bytes else self.settings.playback_mode

        play = None
        last_exc: Exception | None = None
        try:
            await self.session.commit()
            play = await self.adapter.get_playback_url(None, copy.quark_file_id)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if isinstance(exc, FileNotFoundError) or is_permanent_source_error(exc):
                copy.status = CopyStatus.missing
                await self.session.flush()
                replacement, retry_job, retry_error = await self.transfer.ensure_transferred(
                    media_file_id,
                    wait=True,
                    verify_existing=True,
                )
                if replacement:
                    try:
                        await self.session.commit()
                        play = await self.adapter.get_playback_url(
                            None, replacement.quark_file_id
                        )
                        copy = replacement
                        prefix_bytes = max(
                            0,
                            int(getattr(copy, "_streamweave_prefix_bytes", 0) or 0),
                        )
                        effective_mode = (
                            "proxy" if prefix_bytes else self.settings.playback_mode
                        )
                        job_id = retry_job.id if retry_job else job_id
                    except Exception as retry_exc:  # noqa: BLE001
                        last_exc = retry_exc
                else:
                    last_exc = RuntimeError(retry_error or str(exc))

        if play is None:
            safe_reason = format_exception_safe(last_exc) if last_exc is not None else "unknown"
            logger.error(
                "get_playback_url failed media_file_id=%s quark_file_id=%s reason=%s",
                media_file_id,
                copy.quark_file_id,
                safe_reason,
            )
            await self._log(media_file_id, job_id, PlaybackStatus.failed, client_ip, safe_reason)
            return ResolveResult(status_code=502, detail="Failed to get playback URL")

        copy.last_played_at = datetime.now(timezone.utc)
        await self.session.flush()

        ttl_seconds = max(1, int(self.settings.play_url_cache_ttl or 1))
        effective_ttl = min(ttl_seconds, max(play.expires_in - 30, 1))
        if self.redis is not None and effective_mode == "redirect":
            try:
                await self.redis.setex(
                    cache_key, effective_ttl,
                    json.dumps({
                        "url": play.url,
                        "copy_version": _copy_version(copy),
                        "prefix_bytes": prefix_bytes,
                    }),
                )
            except Exception:  # noqa: BLE001
                pass
        elif self.playback_cache is not None and effective_mode == "proxy":
            cache_ttl = effective_ttl
            self.playback_cache[media_file_id] = _CachedPlaybackSession(
                location=play.url,
                headers=dict(play.headers),
                expires_at=monotonic() + cache_ttl,
                prefix_bytes=prefix_bytes,
                copy_version=_copy_version(copy),
                quark_file_id=copy.quark_file_id,
            )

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
            mode=effective_mode,
            upstream_headers=play.headers,
            prefix_bytes=prefix_bytes,
            quark_file_id=copy.quark_file_id,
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
                message=redact_text(message) if message is not None else None,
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
