from __future__ import annotations

from pathlib import Path
import re
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import FileResponse, RedirectResponse, JSONResponse
from starlette.responses import StreamingResponse

from apps.api.deps import DbSession, get_redis
from internal.config.settings import get_settings
from internal.config.runtime import get_effective_settings
from internal.playback.prewarm import schedule_next_episode_prewarm
from internal.playback.resolver import PlaybackResolver
from adapters.quark.factory import get_quark_adapter
from adapters.quark.mock import MockQuarkAdapter

router = APIRouter(tags=["playback"])


def _is_media_probe(user_agent: str | None) -> bool:
    value = (user_agent or "").lower()
    return any(marker in value for marker in ("lavf/", "ffprobe", "ffmpeg"))


def _bounded_proxy_range(range_header: str | None, chunk_size: int) -> str:
    """Bound CDN requests that would otherwise stream to EOF very slowly."""
    if not range_header:
        return f"bytes=0-{chunk_size - 1}"
    match = re.fullmatch(r"bytes=(\d+)-", range_header.strip(), re.IGNORECASE)
    if not match:
        return range_header
    start = int(match.group(1))
    return f"bytes={start}-{start + chunk_size - 1}"


def _proxy_range(
    range_header: str | None,
    chunk_size: int,
    user_agent: str | None,
) -> str | None:
    return _bounded_proxy_range(range_header, chunk_size)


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


@router.api_route("/play/{media_file_id}", methods=["GET", "HEAD"])
async def play(
    media_file_id: str,
    request: Request,
    db: DbSession,
    token: Optional[str] = None,
    redis=Depends(get_redis),
):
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
                client = httpx.AsyncClient(
                    timeout=httpx.Timeout(60, read=None),
                    limits=httpx.Limits(
                        max_connections=100,
                        max_keepalive_connections=0,
                    ),
                )
                request.app.state.playback_http_client = client
            async def open_upstream(
                resolve_result,
                range_override: str | None = None,
            ):
                headers = dict(resolve_result.upstream_headers or {})
                if request.method == "GET":
                    chunk_size = (
                        resolver.settings.playback_proxy_chunk_size_mb * 1024 * 1024
                    )
                    proxy_range = range_override or _proxy_range(
                        request.headers.get("range"),
                        chunk_size,
                        request.headers.get("user-agent"),
                    )
                    if proxy_range:
                        headers["Range"] = proxy_range
                    else:
                        headers.pop("Range", None)
                elif request.headers.get("range"):
                    headers["Range"] = request.headers["range"]
                upstream_request = client.build_request(
                    request.method,
                    resolve_result.location,
                    headers=headers,
                )
                return await client.send(upstream_request, stream=True)

            upstream = await open_upstream(result)
            if upstream.status_code in {403, 412}:
                await upstream.aclose()
                resolver.invalidate_playback_cache(media_file_id)
                refreshed = await resolver.resolve(
                    media_file_id, token, client_ip=client_ip
                )
                await db.commit()
                if (
                    refreshed.status_code != 302
                    or not refreshed.location
                    or refreshed.mode != "proxy"
                ):
                    return JSONResponse(
                        status_code=refreshed.status_code,
                        content={
                            "detail": refreshed.detail or "Failed to refresh playback URL",
                            "media_file_id": media_file_id,
                        },
                    )
                result = refreshed
                upstream = await open_upstream(result)

            request_range = request.headers.get("range")
            if (
                request.method == "GET"
                and upstream.status_code == 200
                and request_range
                and _is_open_ended_range(request_range)
                and _proxy_range(
                    request_range,
                    resolver.settings.playback_proxy_chunk_size_mb * 1024 * 1024,
                    request.headers.get("user-agent"),
                )
                != request_range
            ):
                # Some CDNs ignore a bounded Range whose calculated end runs
                # past EOF and return the entire file with 200. This happens
                # when a player seeks near an MP4's trailing moov atom. Retry
                # the client's original open-ended Range so the CDN can clamp
                # the response to the real file end and return a valid 206.
                await upstream.aclose()
                upstream = await open_upstream(result, request_range)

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
            stitch_chunks = (
                request.method == "GET"
                and _is_media_probe(request.headers.get("user-agent"))
                and _is_open_ended_range(request_range)
            )
            first_content_range = _content_range(
                upstream.headers.get("content-range")
            )
            if stitch_chunks and first_content_range:
                first_start, _, total_size = first_content_range
                response_headers["content-length"] = str(total_size - first_start)
                if request_range:
                    response_headers["content-range"] = (
                        f"bytes {first_start}-{total_size - 1}/{total_size}"
                    )
                    upstream_status = 206
                else:
                    response_headers.pop("content-range", None)
                    upstream_status = 200

            # When proxy chunks the response, always signal to the player
            # that this is a partial response so it will request more chunks.
            else:
                upstream_status = upstream.status_code
            if (
                not stitch_chunks
                and not request.headers.get("range")
                and "content-length" in response_headers
            ):
                chunk_len = int(upstream.headers.get("content-length", "0"))
                # Try to extract full file size from CDN content-range
                cr_match = re.search(
                    r"bytes\s+\d+-\d+/(\d+)",
                    upstream.headers.get("content-range", ""),
                    re.IGNORECASE,
                )
                if cr_match:
                    total = int(cr_match.group(1))
                    response_headers["content-range"] = (
                        f"bytes 0-{chunk_len - 1}/{total}"
                    )
                    upstream_status = 206
            range_header = request_range
            if (
                request.method == "GET"
                and upstream_status in {200, 206}
                and not _is_media_probe(request.headers.get("user-agent"))
                and (
                    not range_header
                    or re.match(r"bytes=0(?:-|$)", range_header, re.IGNORECASE)
                )
            ):
                schedule_next_episode_prewarm(media_file_id)
            async def stream_proxy():
                current = upstream
                current_range = first_content_range
                try:
                    while True:
                        async for chunk in current.aiter_raw():
                            yield chunk
                        await current.aclose()
                        if not stitch_chunks or not current_range:
                            return
                        _, current_end, total_size = current_range
                        if current_end >= total_size - 1:
                            return
                        next_start = current_end + 1
                        next_end = min(
                            next_start
                            + resolver.settings.playback_proxy_chunk_size_mb
                            * 1024
                            * 1024
                            - 1,
                            total_size - 1,
                        )
                        current = await open_upstream(
                            result, f"bytes={next_start}-{next_end}"
                        )
                        if current.status_code in {403, 412}:
                            await current.aclose()
                            resolver.invalidate_playback_cache(media_file_id)
                            refreshed = await resolver.resolve(
                                media_file_id, token, client_ip=client_ip
                            )
                            await db.commit()
                            if (
                                refreshed.status_code != 302
                                or not refreshed.location
                                or refreshed.mode != "proxy"
                            ):
                                return
                            result.location = refreshed.location
                            result.upstream_headers = refreshed.upstream_headers
                            current = await open_upstream(
                                result, f"bytes={next_start}-{next_end}"
                            )
                        if current.status_code != 206:
                            await current.aclose()
                            return
                        current_range = _content_range(
                            current.headers.get("content-range")
                        )
                        if not current_range or current_range[0] != next_start:
                            await current.aclose()
                            return
                finally:
                    await current.aclose()

            return StreamingResponse(
                stream_proxy(),
                status_code=upstream_status,
                headers=response_headers,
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


@router.api_route(
    "/mock-quark/stream/{file_id}", methods=["GET", "HEAD"], include_in_schema=False
)
async def mock_quark_stream(file_id: str, request: Request):
    """Serve local development media with Range support."""
    settings = get_settings()
    adapter = get_quark_adapter(settings)
    if not isinstance(adapter, MockQuarkAdapter):
        return JSONResponse(status_code=404, content={"detail": "Not in mock mode"})

    path = adapter.resolve_local_path(file_id)
    if not path or not path.exists():
        return JSONResponse(status_code=404, content={"detail": "Mock file not found"})

    file_size = path.stat().st_size
    range_header = request.headers.get("range")
    content_type = "video/mp4"

    if request.method == "HEAD":
        return Response(
            status_code=200,
            headers={
                "Content-Length": str(file_size),
                "Content-Type": content_type,
                "Accept-Ranges": "bytes",
            },
        )

    if range_header and range_header.startswith("bytes="):
        try:
            rng = range_header.replace("bytes=", "")
            start_s, end_s = (rng.split("-") + [""])[:2]
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else file_size - 1
            end = min(end, file_size - 1)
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
        except Exception:
            pass

    return FileResponse(
        path,
        media_type=content_type,
        headers={"Accept-Ranges": "bytes", "Content-Length": str(file_size)},
    )
