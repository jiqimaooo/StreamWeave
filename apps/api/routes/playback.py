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
from internal.playback.resolver import PlaybackResolver
from adapters.quark.factory import get_quark_adapter
from adapters.quark.mock import MockQuarkAdapter

router = APIRouter(tags=["playback"])


def _bounded_proxy_range(range_header: str | None, chunk_size: int) -> str:
    """Bound CDN requests that would otherwise stream to EOF very slowly."""
    if not range_header:
        return f"bytes=0-{chunk_size - 1}"
    match = re.fullmatch(r"bytes=(\d+)-", range_header.strip(), re.IGNORECASE)
    if not match:
        return range_header
    start = int(match.group(1))
    return f"bytes={start}-{start + chunk_size - 1}"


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
    resolver = PlaybackResolver(db, redis=redis, settings=settings)
    result = await resolver.resolve(media_file_id, token, client_ip=client_ip)
    # Streaming responses may stay open while players issue another Range
    # request. Commit resolver updates now so concurrent ranges do not block on
    # the personal-copy row until the previous response finishes.
    await db.commit()

    if result.status_code == 302 and result.location:
        if result.mode == "proxy":
            upstream_headers = dict(result.upstream_headers or {})
            if request.method == "GET":
                chunk_size = resolver.settings.playback_proxy_chunk_size_mb * 1024 * 1024
                upstream_headers["Range"] = _bounded_proxy_range(
                    request.headers.get("range"), chunk_size
                )
            elif request.headers.get("range"):
                upstream_headers["Range"] = request.headers["range"]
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
            upstream_request = client.build_request(
                request.method,
                result.location,
                headers=upstream_headers,
            )
            upstream = await client.send(upstream_request, stream=True)

            async def stream_upstream():
                try:
                    async for chunk in upstream.aiter_raw():
                        yield chunk
                finally:
                    await upstream.aclose()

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
            return StreamingResponse(
                stream_upstream(),
                status_code=upstream.status_code,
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
