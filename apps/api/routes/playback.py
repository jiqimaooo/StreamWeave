from __future__ import annotations

import asyncio
from dataclasses import dataclass
from contextlib import suppress
import json
from pathlib import Path
import re
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import FileResponse, RedirectResponse, JSONResponse
from sqlalchemy import select
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse

from apps.api.deps import DbSession, get_redis
from internal.common.logging import format_exception_safe, get_logger, redact_text
from internal.common.leases import ActivityLease, LeaseUnavailable
from internal.security.auth import verify_mock_stream_signature, verify_play_token
from internal.transfer.locks import TransferLock
from internal.config.settings import get_settings
from internal.config.runtime import get_effective_settings
from internal.db.base import get_session_factory
from internal.db.models import MediaEpisode, MediaFile, MediaItem
from internal.emby.playback_monitor import schedule_stream_playback_notification
from internal.playback.prewarm import schedule_next_episode_prewarm
from internal.playback.resolver import PlaybackResolver
from internal.playback.repair import queue_failed_playback
from adapters.quark.factory import get_quark_adapter
from adapters.quark.mock import MockQuarkAdapter

router = APIRouter(tags=["playback"])
logger = get_logger(__name__)

_MIB = 1024 * 1024
_AUTO_CHUNK_BUCKETS_MB = (64, 128, 256, 512)
_AUTO_BUFFER_SECONDS = 60
_SMALL_PARALLEL_SEGMENT_SIZE = 1 * _MIB
_SMALL_PARALLEL_RANGE_LIMIT = 16 * _MIB
_PARALLEL_SEGMENT_SIZE = 8 * _MIB
# Quark can throttle one range request heavily, and players often open 2-4
# parallel range requests on start. Keep per-request parallelism bounded at 4
# so one account is not flooded into CDN 403/412/429 rejections.
_PARALLEL_CONNECTIONS = 4
_PARALLEL_BACKGROUND_CONNECTIONS = 16
_PARALLEL_SEGMENT_ATTEMPTS = 3
_PARALLEL_SEGMENT_TIMEOUT_SECONDS = 30
_PROXY_YIELD_SIZE = 256 * 1024
_UPSTREAM_OPEN_ATTEMPTS = 3
_RETRYABLE_UPSTREAM_STATUS_CODES = {401, 403, 412, 429, 500, 502, 503, 504}
_AUTH_REFRESH_STATUS_CODES = {401, 403, 412}
_UPSTREAM_POOL_TIMEOUT_SECONDS = 5


@dataclass(frozen=True)
class _PlaybackMediaProfile:
    file_size: int | None = None
    runtime_seconds: int | None = None


def create_playback_http_client() -> httpx.AsyncClient:
    """Create a bounded client for short-lived upstream range responses."""
    return httpx.AsyncClient(
        follow_redirects=True,
        timeout=httpx.Timeout(
            connect=10,
            read=_PARALLEL_SEGMENT_TIMEOUT_SECONDS,
            write=30,
            pool=_UPSTREAM_POOL_TIMEOUT_SECONDS,
        ),
        limits=httpx.Limits(
            max_connections=100,
            max_keepalive_connections=0,
            keepalive_expiry=5,
        ),
    )


async def _close_upstream(response) -> None:
    """Close an upstream response without masking the playback outcome."""
    if response is None:
        return
    request = getattr(response, "_streamweave_playback_request", None)
    if request is None:
        extensions = getattr(response, "extensions", None)
        if isinstance(extensions, dict):
            request = extensions.get("streamweave_playback_request")
    try:
        await response.aclose()
    except Exception:  # noqa: BLE001
        pass
    finally:
        if request is not None:
            await _release_playback_response(request, response)


def _track_playback_response(request: Request, response, client) -> None:
    """Associate an open response with its client generation.

    The association is deliberately synchronous: after ``client.send`` returns
    there is no await before this registration, so a concurrent pool reset
    cannot close the client between receiving and registering the response.
    """
    if response is None:
        return
    registry = getattr(request.app.state, "playback_http_client_responses", None)
    if registry is None:
        registry = {}
        request.app.state.playback_http_client_responses = registry
    registry[id(response)] = client
    # Keep the request on the response so every existing close path releases
    # the right generation. ``extensions`` is the public httpx escape hatch;
    # the attribute fallback also supports the lightweight test doubles.
    try:
        extensions = getattr(response, "extensions", None)
        if isinstance(extensions, dict):
            extensions["streamweave_playback_request"] = request
        else:
            response._streamweave_playback_request = request
    except Exception:  # noqa: BLE001
        return


def _begin_playback_client_operation(request: Request, client) -> None:
    inflight = getattr(request.app.state, "playback_http_client_inflight", None)
    if inflight is None:
        inflight = []
        request.app.state.playback_http_client_inflight = inflight
    inflight.append(client)


def _end_playback_client_operation(request: Request, client) -> None:
    inflight = getattr(request.app.state, "playback_http_client_inflight", None)
    if not inflight:
        return
    for index, active in enumerate(inflight):
        if active is client:
            del inflight[index]
            return


def _playback_client_has_activity(request: Request, client) -> bool:
    registry = getattr(request.app.state, "playback_http_client_responses", {})
    if any(existing is client for existing in registry.values()):
        return True
    inflight = getattr(request.app.state, "playback_http_client_inflight", [])
    return any(active is client for active in inflight)


async def _close_retired_client_if_idle(request: Request, client) -> None:
    retired = getattr(request.app.state, "playback_http_client_retired", None)
    if not retired or client not in retired:
        return
    if _playback_client_has_activity(request, client):
        return
    retired.remove(client)
    await _close_client(client)


async def _release_playback_response(request: Request, response) -> None:
    registry = getattr(request.app.state, "playback_http_client_responses", None)
    if not registry:
        return
    client = registry.pop(id(response), None)
    if client is None:
        return
    retired = getattr(request.app.state, "playback_http_client_retired", None)
    if not retired or client not in retired:
        return
    if _playback_client_has_activity(request, client):
        return
    await _close_retired_client_if_idle(request, client)


async def _close_client(client) -> None:
    if client is None:
        return
    try:
        await client.aclose()
    except Exception:  # noqa: BLE001
        return


async def _reset_playback_http_client(request: Request, current) -> None:
    """Replace a poisoned pool without interrupting active playback streams."""
    lock = getattr(request.app.state, "playback_http_client_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        request.app.state.playback_http_client_lock = lock
    async with lock:
        active = getattr(request.app.state, "playback_http_client", None)
        if active is not current:
            return
        replacement = create_playback_http_client()
        request.app.state.playback_http_client = replacement
        retired = getattr(request.app.state, "playback_http_client_retired", None)
        if retired is None:
            retired = []
            request.app.state.playback_http_client_retired = retired
        if current not in retired:
            retired.append(current)
        if not _playback_client_has_activity(request, current):
            retired.remove(current)
            await _close_client(current)


def _is_media_probe(user_agent: str | None) -> bool:
    value = (user_agent or "").lower()
    return any(marker in value for marker in ("lavf/", "ffprobe", "ffmpeg"))


def _bounded_proxy_range(
    range_header: str | None,
    chunk_size: int,
    total_size: int | None = None,
) -> str:
    """Bound CDN requests that would otherwise stream to EOF very slowly."""
    if not range_header:
        end = chunk_size - 1
        if total_size and total_size > 0:
            end = min(end, total_size - 1)
        return f"bytes=0-{end}"
    normalized = range_header.strip()
    open_ended = re.fullmatch(r"bytes=(\d+)-", normalized, re.IGNORECASE)
    bounded = re.fullmatch(
        r"bytes=(\d+)-(\d+)", normalized, re.IGNORECASE
    )
    suffix = re.fullmatch(r"bytes=-(\d+)", normalized, re.IGNORECASE)
    if suffix:
        length = min(int(suffix.group(1)), chunk_size)
        return f"bytes=-{length}"
    if not open_ended and not bounded:
        return range_header
    start = int((open_ended or bounded).group(1))
    requested_end = int(bounded.group(2)) if bounded else None
    end = start + chunk_size - 1
    if requested_end is not None:
        end = min(end, requested_end)
    elif total_size and 0 <= start < total_size:
        end = min(end, total_size - 1)
    return f"bytes={start}-{end}"


def _proxy_range(
    range_header: str | None,
    chunk_size: int,
    user_agent: str | None,
    total_size: int | None = None,
) -> str | None:
    return _bounded_proxy_range(range_header, chunk_size, total_size)


def _byte_range(value: str | None) -> tuple[int, int] | None:
    match = re.fullmatch(
        r"bytes=(\d+)-(\d+)",
        (value or "").strip(),
        re.IGNORECASE,
    )
    if not match:
        return None
    start, end = (int(part) for part in match.groups())
    if start > end:
        return None
    return start, end


def _suffix_range_length(value: str | None) -> int | None:
    match = re.fullmatch(
        r"bytes=-(\d+)",
        (value or "").strip(),
        re.IGNORECASE,
    )
    if not match:
        return None
    length = int(match.group(1))
    return length if length > 0 else None


def _shift_range_for_prefix(value: str | None, prefix_bytes: int) -> str | None:
    """Translate a logical player range to the physical upstream file."""
    if prefix_bytes <= 0 or not value or _suffix_range_length(value) is not None:
        return value
    match = re.fullmatch(r"bytes=(\d+)-(\d*)", value.strip(), re.IGNORECASE)
    if not match:
        return value
    start = int(match.group(1)) + prefix_bytes
    end = int(match.group(2)) + prefix_bytes if match.group(2) else None
    return f"bytes={start}-{end}" if end is not None else f"bytes={start}-"


def _logical_content_range(
    start: int,
    end: int,
    total_size: int,
    prefix_bytes: int,
) -> tuple[int, int, int]:
    """Map a physical upstream range back to bytes exposed to the player."""
    if prefix_bytes <= 0:
        return start, end, total_size
    return start - prefix_bytes, end - prefix_bytes, total_size - prefix_bytes


def _is_supported_proxy_range(value: str | None) -> bool:
    if not value:
        return True
    normalized = value.strip()
    if _suffix_range_length(normalized) is not None:
        return True
    match = re.fullmatch(
        r"bytes=(\d+)-(\d*)",
        normalized,
        re.IGNORECASE,
    )
    if not match:
        return False
    start = int(match.group(1))
    return not match.group(2) or start <= int(match.group(2))


def _positive_int(value: str | None) -> int | None:
    try:
        parsed = int(value or "")
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _auto_proxy_chunk_size_mb(
    profile: _PlaybackMediaProfile,
    fallback_mb: int,
) -> int:
    """Choose a chunk that covers roughly one minute of average bitrate."""
    if profile.file_size and profile.runtime_seconds:
        target_mb = (
            profile.file_size
            / profile.runtime_seconds
            * _AUTO_BUFFER_SECONDS
            / _MIB
        )
        for bucket in _AUTO_CHUNK_BUCKETS_MB:
            if target_mb <= bucket:
                return bucket
        return _AUTO_CHUNK_BUCKETS_MB[-1]
    return max(
        _AUTO_CHUNK_BUCKETS_MB[0],
        min(fallback_mb, _AUTO_CHUNK_BUCKETS_MB[-1]),
    )


def _parallel_segment_size(range_length: int) -> int:
    """Use smaller upstream pieces for the bounded ranges used by players."""
    if range_length <= _SMALL_PARALLEL_RANGE_LIMIT:
        return min(_SMALL_PARALLEL_SEGMENT_SIZE, _PARALLEL_SEGMENT_SIZE)
    return _PARALLEL_SEGMENT_SIZE


async def _playback_media_profile(db, media_file_id: str) -> _PlaybackMediaProfile:
    row = (
        await db.execute(
            select(
                MediaFile.file_size,
                MediaItem.runtime_minutes,
                MediaEpisode.runtime_minutes,
            )
            .join(MediaItem, MediaItem.id == MediaFile.media_item_id)
            .outerjoin(MediaEpisode, MediaEpisode.id == MediaFile.episode_id)
            .where(MediaFile.id == media_file_id)
        )
    ).one_or_none()
    if row is None:
        return _PlaybackMediaProfile()
    file_size, item_runtime, episode_runtime = row
    runtime_minutes = episode_runtime or item_runtime
    return _PlaybackMediaProfile(
        file_size=int(file_size) if file_size and file_size > 0 else None,
        runtime_seconds=(int(runtime_minutes) * 60)
        if runtime_minutes and runtime_minutes > 0
        else None,
    )


def _content_range(value: str | None) -> tuple[int, int, int] | None:
    match = re.fullmatch(
        r"bytes\s+(\d+)-(\d+)/(\d+)",
        (value or "").strip(),
        re.IGNORECASE,
    )
    if not match:
        return None
    start, end, total = (int(part) for part in match.groups())
    if start > end or end >= total:
        return None
    return start, end, total


def _is_open_ended_range(value: str | None) -> bool:
    return value is None or bool(
        re.fullmatch(r"bytes=\d+-", value.strip(), re.IGNORECASE)
    )


class _PlaybackResponseCleanup:
    """Close an opened upstream even if its response never enters ASGI sending."""
    def __init__(self, response: Response):
        self.response = response
        self.background = response.background
        self.closed = False
        response.background = BackgroundTask(self)

    async def __call__(self):
        if self.closed:
            return
        self.closed = True
        body = getattr(self.response, "body_iterator", None)
        try:
            if body is not None and hasattr(body, "aclose"):
                with suppress(Exception):
                    await body.aclose()
        finally:
            if self.background is not None:
                await self.background()


class _ActivePlaybackResponse(Response):
    """Keep the activity lease alive through ASGI streaming and disconnect cleanup."""
    def __init__(self, response: Response, activity: ActivityLease, cleanup=None):
        super().__init__(status_code=response.status_code)
        self.response = response
        self.activity = activity
        self.cleanup = cleanup or _PlaybackResponseCleanup(response)
        self.raw_headers = response.raw_headers

    async def __call__(self, scope, receive, send):
        try:
            async with self.activity.keepalive():
                await self.response(scope, receive, send)
        finally:
            try:
                await self.cleanup()
            finally:
                with suppress(LeaseUnavailable):
                    await self.activity.release()


def _extract_playback_error_reason(response: Response) -> str:
    """Extract a concise, redacted reason from a failed playback HTTP response."""
    code = response.status_code
    detail = ""
    raw_body = getattr(response, "body", None)
    if isinstance(raw_body, (bytes, bytearray)) and raw_body:
        try:
            parsed = json.loads(raw_body.decode("utf-8", errors="replace"))
            if isinstance(parsed, dict) and parsed.get("detail"):
                detail = str(parsed["detail"]).strip()
        except (TypeError, ValueError):
            pass
    if detail:
        return f"playback_http_{code}: {redact_text(detail)[:350]}"
    return f"playback_http_{code}"


@router.api_route("/play/{media_file_id}", methods=["GET", "HEAD"])
async def play(
    media_file_id: str,
    request: Request,
    db: DbSession,
    token: Optional[str] = None,
    redis=Depends(get_redis),
):
    if not verify_play_token(
        token or request.query_params.get("token"),
        media_file_id=media_file_id,
    ):
        return JSONResponse(status_code=401, content={"detail": "Invalid play token"})
    lock = None
    activity = None
    cleanup = None
    acquired = False
    try:
        settings = await get_effective_settings(db)
        await db.commit()
        lock = TransferLock(redis, allow_local=settings.app_env in {"development", "test"})
        deadline = asyncio.get_running_loop().time() + max(1.0, settings.transfer_wait_timeout)
        poll_interval = max(0.1, settings.transfer_poll_interval)
        while not acquired:
            acquired = await lock.acquire(media_file_id)
            if acquired:
                break
            if asyncio.get_running_loop().time() >= deadline:
                return JSONResponse(status_code=503, content={"detail": "Resource is busy"},
                                    headers={"Retry-After": "2"})
            await asyncio.sleep(poll_interval)
        activity = ActivityLease(await lock.backend(), f"playback:active:{media_file_id}",
                                 ttl=90, allow_local=lock.allow_local)
        await activity.acquire()
        await lock.release(media_file_id)
        acquired = False
        async with activity.keepalive():
            response = await _play_response(media_file_id, request, db, token, await lock.backend())
            if response.status_code in {500, 502, 504}:
                await queue_failed_playback(media_file_id, _extract_playback_error_reason(response))
            elif (request.scope.get("method") or "").upper() == "GET" and response.status_code in {200, 206, 302}:
                schedule_stream_playback_notification(
                    media_file_id,
                    user_agent=request.headers.get("user-agent"),
                    client_ip=request.client.host if request.client else None,
                    range_header=request.headers.get("range"),
                )
            cleanup = _PlaybackResponseCleanup(response)
        return _ActivePlaybackResponse(response, activity, cleanup)
    except LeaseUnavailable:
        if cleanup is not None:
            await cleanup()
        if activity is not None:
            with suppress(LeaseUnavailable):
                await activity.release()
        return JSONResponse(status_code=503, content={"detail": "Playback coordination unavailable"},
                            headers={"Retry-After": "5"})
    except Exception as exc:
        logger.error(
            "Playback request failed media_file_id=%s error=%s",
            media_file_id,
            format_exception_safe(exc),
        )
        if cleanup is not None:
            await cleanup()
        if activity is not None:
            with suppress(LeaseUnavailable):
                await activity.release()
        if hasattr(db, "rollback"):
            await db.rollback()
        err_detail = redact_text(str(exc))[:300]
        reason = f"playback_internal_error: {type(exc).__name__}" + (f" ({err_detail})" if err_detail else "")
        await queue_failed_playback(media_file_id, reason)
        return JSONResponse(
            status_code=503,
            content={"detail": "Playback temporarily unavailable; automatic repair queued"},
            headers={"Retry-After": "5"},
        )
    except BaseException:
        if cleanup is not None:
            await cleanup()
        if activity is not None:
            with suppress(LeaseUnavailable):
                await activity.release()
        raise
    finally:
        if acquired:
            with suppress(LeaseUnavailable):
                await lock.release(media_file_id)


async def _play_response(media_file_id, request, db, token, redis):
    # Also accept token from query already via param; header optional
    if token is None:
        token = request.query_params.get("token")
    client_ip = request.client.host if request.client else None
    settings = await get_effective_settings(db)
    playback_cache = getattr(request.app.state, "playback_session_cache", None)
    if playback_cache is None:
        playback_cache = {}
        request.app.state.playback_session_cache = playback_cache
    resolver = PlaybackResolver(
        db,
        redis=redis,
        settings=settings,
        playback_cache=playback_cache,
    )
    result = await resolver.resolve(media_file_id, token, client_ip=client_ip)
    media_profile = _PlaybackMediaProfile()
    proxy_chunk_size = settings.playback_proxy_chunk_size_mb * _MIB
    if result.status_code == 302 and result.location and result.mode == "proxy":
        # Load the profile before commit. Streaming responses can stay open for
        # minutes, so no database transaction should be created afterwards.
        media_profile = await _playback_media_profile(db, media_file_id)
        if result.prefix_bytes and media_profile.file_size:
            media_profile = _PlaybackMediaProfile(
                file_size=max(0, media_profile.file_size - result.prefix_bytes),
                runtime_seconds=media_profile.runtime_seconds,
            )
        if settings.playback_proxy_chunk_mode == "auto":
            proxy_chunk_size = _auto_proxy_chunk_size_mb(
                media_profile,
                settings.playback_proxy_chunk_size_mb,
            ) * _MIB
    # Streaming responses may stay open while players issue another Range
    # request. Commit resolver updates now so concurrent ranges do not block on
    # the personal-copy row until the previous response finishes.
    await db.commit()

    if result.status_code == 302 and result.location:
        if result.mode == "proxy":
            client = getattr(request.app.state, "playback_http_client", None)
            if client is None:
                # ASGI test harnesses may not run lifespan. Production creates
                # and closes this application-scoped pool in apps.api.main.
                client = create_playback_http_client()
                request.app.state.playback_http_client = client

            parallel_segment_semaphore = getattr(
                request.app.state,
                "playback_parallel_segment_semaphore",
                None,
            )
            if parallel_segment_semaphore is None:
                parallel_segment_semaphore = asyncio.Semaphore(
                    _PARALLEL_BACKGROUND_CONNECTIONS
                )
                request.app.state.playback_parallel_segment_semaphore = (
                    parallel_segment_semaphore
                )

            request_range = request.headers.get("range")
            user_agent = request.headers.get("user-agent")
            stitch_chunks = (
                request.method == "GET"
                and _is_open_ended_range(request_range)
                and (
                    _is_media_probe(user_agent)
                    or request_range is not None
                )
            )
            if not _is_supported_proxy_range(request_range):
                invalid_range_headers = {}
                if media_profile.file_size:
                    invalid_range_headers["Content-Range"] = (
                        f"bytes */{media_profile.file_size}"
                    )
                return Response(status_code=416, headers=invalid_range_headers)
            response_range = (
                "bytes=0-0"
                if request.method == "HEAD" and not request_range
                else _proxy_range(
                    request_range,
                    proxy_chunk_size,
                    user_agent,
                    media_profile.file_size,
                )
            )
            upstream_range = _shift_range_for_prefix(response_range, result.prefix_bytes)
            parallel_target_range = _byte_range(upstream_range)
            parallel_segment_size = _PARALLEL_SEGMENT_SIZE
            if request.method == "GET" and parallel_target_range:
                target_length = (
                    parallel_target_range[1] - parallel_target_range[0] + 1
                )
                parallel_segment_size = _parallel_segment_size(target_length)
            if (
                request.method == "GET"
                and parallel_target_range
                and target_length > parallel_segment_size
            ):
                first_start = parallel_target_range[0]
                upstream_range = (
                    f"bytes={first_start}-"
                    f"{first_start + parallel_segment_size - 1}"
                )
            else:
                parallel_target_range = None

            async def open_upstream(
                resolve_result,
                requested_range: str | None,
            ):
                operation_client = getattr(
                    request.app.state,
                    "playback_http_client",
                    client,
                )
                headers = dict(resolve_result.upstream_headers or {})
                if requested_range:
                    headers["Range"] = requested_range
                else:
                    headers.pop("Range", None)
                # A ranged GET is more reliable than HEAD with Quark CDNs and
                # is closed immediately after the response headers arrive.
                upstream_method = (
                    "GET"
                    if request.method == "HEAD" and requested_range
                    else request.method
                )
                upstream_request = operation_client.build_request(
                    upstream_method,
                    resolve_result.location,
                    headers=headers,
                )
                _begin_playback_client_operation(request, operation_client)
                opened = None
                try:
                    async with asyncio.timeout(_PARALLEL_SEGMENT_TIMEOUT_SECONDS):
                        opened = await operation_client.send(
                            upstream_request,
                            stream=True,
                        )
                    _track_playback_response(request, opened, operation_client)
                    return opened
                except httpx.PoolTimeout:
                    logger.warning(
                        "Playback upstream pool timeout media_file_id=%s range=%s",
                        media_file_id,
                        requested_range or "full",
                    )
                    await _reset_playback_http_client(request, operation_client)
                    raise
                except (TimeoutError, httpx.HTTPError, OSError):
                    raise
                except BaseException:
                    if opened is not None:
                        with suppress(Exception):
                            await opened.aclose()
                    raise
                finally:
                    _end_playback_client_operation(request, operation_client)
                    await _close_retired_client_if_idle(
                        request,
                        operation_client,
                    )

            async def open_with_auth_refresh(resolve_result, requested_range):
                current_result = resolve_result
                last_error = ""
                for attempt in range(_UPSTREAM_OPEN_ATTEMPTS):
                    should_backoff = False
                    try:
                        opened = await open_upstream(current_result, requested_range)
                    except (TimeoutError, httpx.HTTPError, OSError) as exc:
                        last_error = type(exc).__name__
                        should_backoff = True
                    else:
                        if opened.status_code not in _RETRYABLE_UPSTREAM_STATUS_CODES:
                            return current_result, opened, None
                        last_error = f"HTTP {opened.status_code}"
                        should_backoff = opened.status_code not in _AUTH_REFRESH_STATUS_CODES
                        await _close_upstream(opened)

                    if attempt + 1 >= _UPSTREAM_OPEN_ATTEMPTS:
                        logger.warning(
                            "Playback upstream open failed media_file_id=%s range=%s attempts=%s last_error=%s",
                            media_file_id,
                            requested_range,
                            _UPSTREAM_OPEN_ATTEMPTS,
                            last_error,
                        )
                        return current_result, None, JSONResponse(
                            status_code=502,
                            content={
                                "detail": "上游视频源暂时不可用，请稍后重试",
                                "media_file_id": media_file_id,
                            },
                        )

                    if should_backoff:
                        delay = min(
                            0.4 * (attempt + 1),
                            max(0.01, float(_PARALLEL_SEGMENT_TIMEOUT_SECONDS)),
                        )
                        await asyncio.sleep(delay)

                    try:
                        resolver.invalidate_playback_cache(
                            media_file_id,
                            quark_file_id=current_result.quark_file_id,
                            reset_auth=not should_backoff,
                        )
                    except TypeError:
                        resolver.invalidate_playback_cache(media_file_id)
                    refreshed = await resolver.resolve(
                        media_file_id, token, client_ip=client_ip
                    )
                    await db.commit()
                    if (
                        refreshed.status_code == 302
                        and refreshed.location
                        and refreshed.mode == "redirect"
                    ):
                        return refreshed, None, RedirectResponse(
                            url=refreshed.location,
                            status_code=302,
                        )
                    if (
                        refreshed.status_code != 302
                        or not refreshed.location
                        or refreshed.mode != "proxy"
                    ):
                        logger.warning(
                            "Playback refresh failed media_file_id=%s status=%s detail=%s",
                            media_file_id,
                            refreshed.status_code,
                            refreshed.detail,
                        )
                        error_status = (
                            502
                            if refreshed.status_code == 302
                            else refreshed.status_code
                        )
                        return refreshed, None, JSONResponse(
                            status_code=error_status,
                            content={
                                "detail": refreshed.detail
                                or "刷新上游播放地址失败",
                                "media_file_id": media_file_id,
                            },
                        )
                    current_result = refreshed

                raise RuntimeError(f"unreachable upstream retry state: {last_error}")

            try:
                result, upstream, refresh_error = await open_with_auth_refresh(
                    result, upstream_range
                )
            except (TimeoutError, httpx.HTTPError, OSError):
                return JSONResponse(
                    status_code=502,
                    content={
                        "detail": "连接上游视频源超时",
                        "media_file_id": media_file_id,
                    },
                )
            if refresh_error is not None:
                return refresh_error

            expected_range = _byte_range(upstream_range)
            if upstream.status_code == 200 and expected_range:
                start, requested_end = expected_range
                total_size = (
                    _positive_int(upstream.headers.get("content-length"))
                    or media_profile.file_size
                )
                corrected_end = (
                    min(requested_end, total_size - 1)
                    if total_size and start < total_size
                    else None
                )
                corrected_range = (
                    f"bytes={start}-{corrected_end}"
                    if corrected_end is not None
                    else None
                )
                # A 200 body always starts at byte zero. It is safe to cap a
                # first chunk (or strip a small recoverable container prefix
                # starting at byte zero), but a seek must be retried with a precise end.
                if request.method == "GET" and start > 0:
                    if corrected_range and corrected_range != upstream_range:
                        await _close_upstream(upstream)
                        upstream_range = corrected_range
                        try:
                            result, upstream, refresh_error = await open_with_auth_refresh(
                                result, upstream_range
                            )
                        except (TimeoutError, httpx.HTTPError, OSError):
                            return JSONResponse(
                                status_code=502,
                                content={
                                    "detail": "连接上游视频源超时",
                                    "media_file_id": media_file_id,
                                },
                            )
                        if refresh_error is not None:
                            return refresh_error
                    elif not (result.prefix_bytes > 0 and start == result.prefix_bytes):
                        await _close_upstream(upstream)
                        return JSONResponse(
                            status_code=502,
                            content={
                                "detail": "上游未正确响应分段请求",
                                "media_file_id": media_file_id,
                            },
                        )

            if upstream.status_code == 416:
                response_headers = {
                    key: value
                    for key, value in upstream.headers.items()
                    if key.lower() in {"accept-ranges", "content-range"}
                }
                content_range = response_headers.get("content-range")
                if result.prefix_bytes and content_range:
                    match = re.fullmatch(r"bytes \*/(\d+)", content_range.strip(), re.IGNORECASE)
                    if match:
                        response_headers["content-range"] = (
                            f"bytes */{max(0, int(match.group(1)) - result.prefix_bytes)}"
                        )
                await _close_upstream(upstream)
                return Response(status_code=416, headers=response_headers)

            response_headers = {
                key: value
                for key, value in upstream.headers.items()
                if key.lower()
                in {
                    "accept-ranges",
                    "content-length",
                    "content-range",
                    "content-type",
                    "etag",
                    "last-modified",
                }
            }
            expected_range = _byte_range(upstream_range)
            suffix_length = _suffix_range_length(upstream_range)
            first_content_range = _content_range(
                upstream.headers.get("content-range")
            )
            skip_initial_bytes = 0
            if expected_range:
                expected_start, expected_end = expected_range
                if upstream.status_code == 206 and first_content_range:
                    actual_start, actual_end, total_size = first_content_range
                    if actual_start != expected_start:
                        await _close_upstream(upstream)
                        return JSONResponse(
                            status_code=502,
                            content={
                                "detail": "上游返回了错误的分段位置",
                                "media_file_id": media_file_id,
                            },
                        )
                    first_content_range = (
                        actual_start,
                        min(actual_end, expected_end),
                        total_size,
                    )
                elif upstream.status_code == 200 and (
                    expected_start == 0
                    or request.method == "HEAD"
                    or (result.prefix_bytes > 0 and expected_start == result.prefix_bytes)
                ):
                    total_size = (
                        _positive_int(upstream.headers.get("content-length"))
                        or media_profile.file_size
                    )
                    if not total_size or expected_start >= total_size:
                        first_content_range = None
                    else:
                        first_content_range = (
                            expected_start,
                            min(expected_end, total_size - 1),
                            total_size,
                        )
                        if request.method == "GET" and expected_start > 0:
                            skip_initial_bytes = expected_start
                else:
                    first_content_range = None
                if first_content_range is None:
                    await _close_upstream(upstream)
                    return JSONResponse(
                        status_code=502,
                        content={
                            "detail": "上游未返回可验证的分段响应",
                            "media_file_id": media_file_id,
                        },
                    )
                first_start, first_end, total_size = first_content_range
                logical_start, logical_end, logical_total_size = _logical_content_range(
                    first_start, first_end, total_size, result.prefix_bytes
                )
                response_headers["accept-ranges"] = "bytes"
                response_headers["content-range"] = (
                    f"bytes {logical_start}-{logical_end}/{logical_total_size}"
                )
                response_headers["content-length"] = str(
                    first_end - first_start + 1
                )
                upstream_status = 206
                first_limit = first_end - first_start + 1 + skip_initial_bytes
            elif suffix_length:
                if upstream.status_code != 206 or not first_content_range:
                    await _close_upstream(upstream)
                    return JSONResponse(
                        status_code=502,
                        content={
                            "detail": "上游未正确响应尾部分段请求",
                            "media_file_id": media_file_id,
                        },
                    )
                first_start, first_end, total_size = first_content_range
                if (
                    first_end != total_size - 1
                    or first_end - first_start + 1 > suffix_length
                ):
                    await _close_upstream(upstream)
                    return JSONResponse(
                        status_code=502,
                        content={
                            "detail": "上游返回了错误的尾部分段位置",
                            "media_file_id": media_file_id,
                        },
                    )
                if result.prefix_bytes > 0 and first_start < result.prefix_bytes:
                    if first_end < result.prefix_bytes:
                        await _close_upstream(upstream)
                        return Response(
                            status_code=416,
                            headers={"content-range": f"bytes */{max(0, total_size - result.prefix_bytes)}"},
                        )
                    skip_initial_bytes = result.prefix_bytes - first_start
                    clamped_start = result.prefix_bytes
                else:
                    clamped_start = first_start
                response_headers["accept-ranges"] = "bytes"
                logical_start, logical_end, logical_total_size = _logical_content_range(
                    clamped_start, first_end, total_size, result.prefix_bytes
                )
                response_headers["content-range"] = (
                    f"bytes {logical_start}-{logical_end}/{logical_total_size}"
                )
                response_headers["content-length"] = str(
                    logical_end - logical_start + 1
                )
                upstream_status = 206
                first_limit = first_end - first_start + 1
            else:
                upstream_status = upstream.status_code
                first_limit = _positive_int(
                    upstream.headers.get("content-length")
                )

            declared_length = upstream.headers.get("content-length")
            if (
                first_limit is not None
                and declared_length is not None
                and declared_length.isdecimal()
                and int(declared_length) < first_limit
            ):
                await _close_upstream(upstream)
                return JSONResponse(
                    status_code=502,
                    content={
                        "detail": "上游分段数据长度不完整",
                        "media_file_id": media_file_id,
                    },
                )

            parallel_response_range: tuple[int, int, int] | None = None
            if parallel_target_range and first_content_range and skip_initial_bytes == 0:
                target_start, target_end = parallel_target_range
                first_start, first_end, total_size = first_content_range
                response_end = (
                    total_size - 1
                    if stitch_chunks
                    else min(target_end, total_size - 1)
                )
                expected_first_end = min(
                    target_start + parallel_segment_size - 1,
                    response_end,
                )
                if (
                    first_start == target_start
                    and first_end == expected_first_end
                    and response_end > first_end
                ):
                    parallel_response_range = (
                        target_start,
                        response_end,
                        total_size,
                    )
            if stitch_chunks and first_content_range:
                first_start, _, total_size = first_content_range
                logical_start, _, logical_total_size = _logical_content_range(
                    first_start, first_start, total_size, result.prefix_bytes
                )
                response_headers["content-length"] = str(logical_total_size - logical_start)
                if request_range:
                    response_headers["content-range"] = (
                        f"bytes {logical_start}-{logical_total_size - 1}/{logical_total_size}"
                    )
                    upstream_status = 206
                else:
                    response_headers.pop("content-range", None)
                    upstream_status = 200
            elif parallel_response_range:
                response_start, response_end, total_size = (
                    parallel_response_range
                )
                logical_start, logical_end, logical_total_size = _logical_content_range(
                    response_start, response_end, total_size, result.prefix_bytes
                )
                response_headers["content-range"] = (
                    f"bytes {logical_start}-{logical_end}/{logical_total_size}"
                )
                response_headers["content-length"] = str(
                    logical_end - logical_start + 1
                )
                upstream_status = 206

            if request.method == "HEAD":
                if not request_range and first_content_range:
                    response_headers["content-length"] = str(
                        max(0, first_content_range[2] - result.prefix_bytes)
                    )
                    response_headers.pop("content-range", None)
                    upstream_status = 200
                await _close_upstream(upstream)
                return Response(
                    status_code=upstream_status,
                    headers=response_headers,
                )

            if (
                upstream_status in {200, 206}
                and not _is_media_probe(user_agent)
                and (
                    not request_range
                    or re.match(r"bytes=0(?:-|$)", request_range, re.IGNORECASE)
                )
            ):
                schedule_next_episode_prewarm(media_file_id)

            async def read_parallel_segment(
                segment_start: int,
                segment_end: int,
                total_size: int,
            ) -> tuple[str, bytearray | None]:
                expected_length = segment_end - segment_start + 1

                async def read_once() -> tuple[str, bytearray | None]:
                    segment = None
                    try:
                        segment = await open_upstream(
                            result,
                            f"bytes={segment_start}-{segment_end}",
                        )
                        if segment.status_code in _AUTH_REFRESH_STATUS_CODES:
                            return "auth", None
                        if segment.status_code != 206:
                            return "retry", None
                        actual_range = _content_range(
                            segment.headers.get("content-range")
                        )
                        if (
                            not actual_range
                            or actual_range[0] != segment_start
                            or actual_range[1] < segment_end
                            or actual_range[2] != total_size
                        ):
                            return "retry", None
                        declared_length = segment.headers.get("content-length")
                        if (
                            declared_length is not None
                            and declared_length.isdecimal()
                            and int(declared_length) < expected_length
                        ):
                            return "retry", None
                        remaining = expected_length
                        payload = bytearray()
                        iterator = segment.aiter_raw().__aiter__()
                        while remaining > 0:
                            try:
                                async with asyncio.timeout(
                                    _PARALLEL_SEGMENT_TIMEOUT_SECONDS
                                ):
                                    chunk = await anext(iterator)
                            except StopAsyncIteration:
                                break
                            value = chunk[:remaining]
                            if value:
                                payload.extend(value)
                                remaining -= len(value)
                        if remaining:
                            return "retry", None
                        return "ok", payload
                    finally:
                        if segment is not None:
                            await _close_upstream(segment)

                last_outcome = "retry"
                for _ in range(_PARALLEL_SEGMENT_ATTEMPTS):
                    try:
                        async with parallel_segment_semaphore:
                            outcome, payload = await read_once()
                    except (TimeoutError, httpx.HTTPError, OSError) as exc:
                        last_outcome = type(exc).__name__
                        outcome, payload = "retry", None
                    else:
                        last_outcome = outcome
                    if outcome in {"ok", "auth"}:
                        return outcome, payload
                logger.warning(
                    "Playback segment failed media_file_id=%s range=bytes=%s-%s "
                    "attempts=%s reason=%s",
                    media_file_id,
                    segment_start,
                    segment_end,
                    _PARALLEL_SEGMENT_ATTEMPTS,
                    last_outcome,
                )
                return "error", None

            async def refresh_parallel_source() -> bool:
                try:
                    resolver.invalidate_playback_cache(
                        media_file_id,
                        quark_file_id=result.quark_file_id,
                        reset_auth=True,
                    )
                except TypeError:
                    resolver.invalidate_playback_cache(media_file_id)
                async with get_session_factory()() as refresh_db:
                    refresh_settings = await get_effective_settings(refresh_db)
                    refresh_resolver = PlaybackResolver(
                        refresh_db,
                        redis=redis,
                        settings=refresh_settings,
                        playback_cache=playback_cache,
                    )
                    refreshed = await refresh_resolver.resolve(
                        media_file_id,
                        token,
                        client_ip=client_ip,
                    )
                    await refresh_db.commit()
                if (
                    refreshed.status_code != 302
                    or not refreshed.location
                    or refreshed.mode != "proxy"
                ):
                    return False
                result.location = refreshed.location
                result.upstream_headers = refreshed.upstream_headers
                result.prefix_bytes = refreshed.prefix_bytes
                return True

            async def stream_parallel_proxy(
                response_end: int,
                total_size: int,
            ):
                pending: dict[
                    int,
                    tuple[
                        int,
                        int,
                        asyncio.Task[tuple[str, bytearray | None]],
                    ],
                ] = {}
                next_index = 0
                expected_index = 0
                next_start = first_content_range[1] + 1
                refreshed_segments: set[int] = set()

                def fill_window(limit: int = _PARALLEL_CONNECTIONS) -> None:
                    nonlocal next_index, next_start
                    while (
                        len(pending) < limit
                        and next_start <= response_end
                    ):
                        segment_end = min(
                            next_start + parallel_segment_size - 1,
                            response_end,
                        )
                        pending[next_index] = (
                            next_start,
                            segment_end,
                            asyncio.create_task(
                                read_parallel_segment(
                                    next_start,
                                    segment_end,
                                    total_size,
                                )
                            ),
                        )
                        next_index += 1
                        next_start = segment_end + 1

                async def cancel_pending() -> None:
                    tasks = [entry[2] for entry in pending.values()]
                    for task in tasks:
                        task.cancel()
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)
                    pending.clear()

                async def emit_payload(payload: bytearray):
                    for offset in range(0, len(payload), _PROXY_YIELD_SIZE):
                        yield bytes(payload[offset : offset + _PROXY_YIELD_SIZE])

                try:
                    # The already-open first segment occupies one slot while
                    # the background window fills the remaining slots.
                    fill_window(_PARALLEL_CONNECTIONS - 1)
                    remaining = first_limit
                    first_iterator = upstream.aiter_raw().__aiter__()
                    while remaining > 0:
                        try:
                            async with asyncio.timeout(
                                _PARALLEL_SEGMENT_TIMEOUT_SECONDS
                            ):
                                chunk = await anext(first_iterator)
                        except (
                            StopAsyncIteration,
                            TimeoutError,
                            httpx.HTTPError,
                            OSError,
                        ):
                            break
                        payload = chunk[:remaining]
                        if payload:
                            yield payload
                            remaining -= len(payload)
                    await _close_upstream(upstream)

                    if remaining:
                        retry_start = first_content_range[1] - remaining + 1
                        outcome, payload = await read_parallel_segment(
                            retry_start,
                            first_content_range[1],
                            total_size,
                        )
                        reset_window = outcome == "auth"
                        if reset_window:
                            await cancel_pending()
                            if not await refresh_parallel_source():
                                logger.warning(
                                    "Playback source refresh failed media_file_id=%s "
                                    "range=bytes=%s-%s",
                                    media_file_id,
                                    retry_start,
                                    first_content_range[1],
                                )
                                await queue_failed_playback(media_file_id, "parallel_source_refresh_failed")
                                return
                            outcome, payload = await read_parallel_segment(
                                retry_start,
                                first_content_range[1],
                                total_size,
                            )
                        if outcome != "ok" or payload is None:
                            logger.warning(
                                "Playback first segment could not resume "
                                "media_file_id=%s range=bytes=%s-%s reason=%s",
                                media_file_id,
                                retry_start,
                                first_content_range[1],
                                outcome,
                            )
                            await queue_failed_playback(media_file_id, "parallel_segment_failed")
                            return
                        async for chunk in emit_payload(payload):
                            yield chunk
                        del payload
                        if reset_window:
                            next_index = 0
                            expected_index = 0
                            next_start = first_content_range[1] + 1
                    fill_window()

                    while pending:
                        segment_start, _, task = pending[expected_index]
                        outcome, payload = await task
                        if outcome == "auth":
                            if segment_start in refreshed_segments:
                                logger.warning(
                                    "Playback source remained unauthorized after refresh "
                                    "media_file_id=%s segment_start=%s",
                                    media_file_id,
                                    segment_start,
                                )
                                await queue_failed_playback(media_file_id, "parallel_source_refresh_failed")
                                return
                            refreshed_segments.add(segment_start)
                            await cancel_pending()
                            if not await refresh_parallel_source():
                                logger.warning(
                                    "Playback source refresh failed media_file_id=%s "
                                    "segment_start=%s",
                                    media_file_id,
                                    segment_start,
                                )
                                await queue_failed_playback(media_file_id, "parallel_source_refresh_failed")
                                return
                            next_start = segment_start
                            next_index = expected_index
                            fill_window()
                            continue
                        pending.pop(expected_index)
                        if outcome != "ok" or payload is None:
                            logger.warning(
                                "Playback stream stopped at failed segment "
                                "media_file_id=%s segment_start=%s reason=%s",
                                media_file_id,
                                segment_start,
                                outcome,
                            )
                            await queue_failed_playback(media_file_id, "parallel_segment_failed")
                            return
                        expected_index += 1
                        async for chunk in emit_payload(payload):
                            yield chunk
                        del payload
                        fill_window()
                finally:
                    await _close_upstream(upstream)
                    await cancel_pending()

            async def stream_proxy():
                current = upstream
                current_range = first_content_range
                current_limit = first_limit
                pending_skip = skip_initial_bytes
                stitched_total_size = (
                    first_content_range[2] if first_content_range else None
                )
                try:
                    while True:
                        remaining = current_limit
                        async for chunk in current.aiter_raw():
                            if remaining is None:
                                if pending_skip > 0:
                                    if len(chunk) <= pending_skip:
                                        pending_skip -= len(chunk)
                                        continue
                                    chunk = chunk[pending_skip:]
                                    pending_skip = 0
                                yield chunk
                                continue
                            if remaining <= 0:
                                break
                            payload = chunk[:remaining]
                            if payload:
                                remaining -= len(payload)
                                if pending_skip > 0:
                                    if len(payload) <= pending_skip:
                                        pending_skip -= len(payload)
                                        continue
                                    payload = payload[pending_skip:]
                                    pending_skip = 0
                                if payload:
                                    yield payload
                            if remaining <= 0:
                                break
                        await _close_upstream(current)
                        if remaining is not None and remaining > 0:
                            logger.warning(
                                "Playback upstream ended early media_file_id=%s "
                                "remaining_bytes=%s",
                                media_file_id,
                                remaining,
                            )
                            await queue_failed_playback(media_file_id, "upstream_stream_ended_early")
                            return
                        if not stitch_chunks or not current_range:
                            return
                        _, current_end, _ = current_range
                        if stitched_total_size is None:
                            return
                        total_size = stitched_total_size
                        if current_end >= total_size - 1:
                            return
                        next_start = current_end + 1
                        next_end = min(
                            next_start + proxy_chunk_size - 1,
                            total_size - 1,
                        )
                        next_range = f"bytes={next_start}-{next_end}"
                        refreshed_once = False
                        current = None
                        for attempt in range(_PARALLEL_SEGMENT_ATTEMPTS):
                            try:
                                candidate = await open_upstream(result, next_range)
                            except (TimeoutError, httpx.HTTPError, OSError):
                                if attempt + 1 >= _PARALLEL_SEGMENT_ATTEMPTS:
                                    raise
                                await asyncio.sleep(0.5 * (attempt + 1))
                                continue
                            if candidate.status_code in _AUTH_REFRESH_STATUS_CODES and not refreshed_once:
                                await _close_upstream(candidate)
                                refreshed_once = True
                                if not await refresh_parallel_source():
                                    logger.warning(
                                        "Playback source refresh failed media_file_id=%s "
                                        "range=%s",
                                        media_file_id,
                                        next_range,
                                    )
                                    await queue_failed_playback(media_file_id, "stream_source_refresh_failed")
                                    return
                                try:
                                    candidate = await open_upstream(result, next_range)
                                except (TimeoutError, httpx.HTTPError, OSError):
                                    if attempt + 1 >= _PARALLEL_SEGMENT_ATTEMPTS:
                                        raise
                                    await asyncio.sleep(0.5 * (attempt + 1))
                                    continue
                            if (
                                candidate.status_code in _RETRYABLE_UPSTREAM_STATUS_CODES
                                and attempt + 1 < _PARALLEL_SEGMENT_ATTEMPTS
                            ):
                                await _close_upstream(candidate)
                                await asyncio.sleep(0.5 * (attempt + 1))
                                continue
                            current = candidate
                            break
                        if current is None or current.status_code != 206:
                            logger.warning(
                                "Playback continuation returned unexpected status "
                                "media_file_id=%s range=%s status=%s",
                                media_file_id,
                                next_range,
                                current.status_code if current is not None else "none",
                            )
                            await _close_upstream(current)
                            await queue_failed_playback(media_file_id, "stream_continuation_failed")
                            return
                        actual_range = _content_range(
                            current.headers.get("content-range")
                        )
                        if (
                            not actual_range
                            or actual_range[0] != next_start
                            or actual_range[2] != total_size
                        ):
                            logger.warning(
                                "Playback continuation returned invalid range "
                                "media_file_id=%s requested_range=%s",
                                media_file_id,
                                next_range,
                            )
                            await _close_upstream(current)
                            await queue_failed_playback(media_file_id, "stream_continuation_failed")
                            return
                        current_range = (
                            next_start,
                            min(actual_range[1], next_end),
                            actual_range[2],
                        )
                        current_limit = (
                            current_range[1] - current_range[0] + 1
                        )
                        current_declared_length = current.headers.get(
                            "content-length"
                        )
                        if (
                            current_declared_length is not None
                            and current_declared_length.isdecimal()
                            and int(current_declared_length) < current_limit
                        ):
                            logger.warning(
                                "Playback continuation declared a short body "
                                "media_file_id=%s range=%s",
                                media_file_id,
                                next_range,
                            )
                            await _close_upstream(current)
                            await queue_failed_playback(media_file_id, "stream_continuation_failed")
                            return
                except (TimeoutError, httpx.HTTPError, OSError) as exc:
                    logger.warning(
                        "Playback continuation interrupted media_file_id=%s reason=%s",
                        media_file_id,
                        type(exc).__name__,
                    )
                    await queue_failed_playback(media_file_id, "upstream_stream_interrupted")
                finally:
                    await _close_upstream(current)

            response_body = (
                stream_parallel_proxy(
                    parallel_response_range[1],
                    parallel_response_range[2],
                )
                if parallel_response_range
                else stream_proxy()
            )
            return StreamingResponse(
                response_body,
                status_code=upstream_status,
                headers=response_headers,
                background=BackgroundTask(_close_upstream, upstream),
            )
        return RedirectResponse(url=result.location, status_code=302)

    headers = {}
    if result.retry_after:
        headers["Retry-After"] = str(result.retry_after)
    return JSONResponse(
        status_code=result.status_code,
        content={"detail": result.detail, "media_file_id": media_file_id},
        headers=headers,
    )


_MOCK_RANGE_RE = re.compile(r"^bytes=(?:(\d+)-(\d*)|-(\d+))$", re.I)


def _parse_mock_byte_range(
    range_header: str | None,
    file_size: int,
) -> tuple[str, int, int]:
    """Parse a single HTTP byte Range header for mock streaming.

    Returns (kind, start, end) where kind is 'none', 'range', or 'unsatisfiable'.
    """
    if not range_header:
        return ("none", 0, max(0, file_size - 1))
    raw = range_header.strip()
    if not raw.lower().startswith("bytes="):
        return ("none", 0, max(0, file_size - 1))
    # Multi-range requests fall back to 200 full body per RFC 9110 compatibility.
    if "," in raw:
        return ("none", 0, max(0, file_size - 1))
    match = _MOCK_RANGE_RE.fullmatch(raw)
    if not match:
        return ("unsatisfiable", 0, 0)
    if file_size <= 0:
        return ("unsatisfiable", 0, 0)
    start_s, end_s, suffix_s = match.groups()
    if suffix_s is not None:
        suffix = int(suffix_s)
        if suffix <= 0:
            return ("unsatisfiable", 0, 0)
        start = max(0, file_size - suffix)
        end = file_size - 1
        return ("range", start, end)
    start = int(start_s)
    end = int(end_s) if end_s else file_size - 1
    if start < 0 or start >= file_size:
        return ("unsatisfiable", 0, 0)
    end = min(end, file_size - 1)
    if start > end:
        return ("unsatisfiable", 0, 0)
    return ("range", start, end)


@router.api_route(
    "/mock-quark/stream/{file_id}", methods=["GET", "HEAD"], include_in_schema=False
)
async def mock_quark_stream(file_id: str, request: Request):
    """Serve local development media with signed auth and RFC-compliant Range support."""
    settings = get_settings()
    if (settings.quark_adapter_mode or "mock").strip().lower() != "mock":
        return JSONResponse(status_code=404, content={"detail": "Not in mock mode"})
    adapter = get_quark_adapter(settings)
    if not isinstance(adapter, MockQuarkAdapter):
        return JSONResponse(status_code=404, content={"detail": "Not in mock mode"})

    exp = request.query_params.get("exp")
    sig = request.query_params.get("sig")
    secret = f"{settings.secret_key}:{settings.play_token}"
    if not verify_mock_stream_signature(file_id, exp, sig, secret=secret):
        return JSONResponse(status_code=401, content={"detail": "Invalid or expired mock stream signature"})

    path = adapter.resolve_local_path(file_id)
    if not path or not path.is_file():
        return JSONResponse(status_code=404, content={"detail": "Mock file not found"})

    file_size = path.stat().st_size
    range_header = request.headers.get("range")
    content_type = "video/mp4"

    range_kind, start, end = _parse_mock_byte_range(range_header, file_size)
    if range_kind == "unsatisfiable":
        return Response(
            status_code=416,
            headers={
                "Content-Range": f"bytes */{file_size}",
                "Accept-Ranges": "bytes",
                "Content-Length": "0",
            },
        )

    if request.method == "HEAD":
        if range_kind == "range":
            length = end - start + 1
            return Response(
                status_code=206,
                headers={
                    "Content-Range": f"bytes {start}-{end}/{file_size}",
                    "Content-Length": str(length),
                    "Content-Type": content_type,
                    "Accept-Ranges": "bytes",
                },
            )
        return Response(
            status_code=200,
            headers={
                "Content-Length": str(file_size),
                "Content-Type": content_type,
                "Accept-Ranges": "bytes",
            },
        )

    if range_kind == "range":
        length = end - start + 1

        def iter_range():
            with path.open("rb") as f:
                f.seek(start)
                remaining = length
                chunk = 64 * 1024
                while remaining > 0:
                    data = f.read(min(chunk, remaining))
                    if not data:
                        break
                    remaining -= len(data)
                    yield data

        return StreamingResponse(
            iter_range(),
            status_code=206,
            media_type=content_type,
            headers={
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Accept-Ranges": "bytes",
                "Content-Length": str(length),
            },
        )

    return FileResponse(
        path,
        media_type=content_type,
        headers={"Accept-Ranges": "bytes", "Content-Length": str(file_size)},
    )
