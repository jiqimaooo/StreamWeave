"""Feishu image resolution, upload caching, and permission circuit-breaking."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import io
import time
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.logging import get_logger
from internal.common.redis import get_redis_client
from internal.config.runtime import get_effective_settings
from internal.config.settings import Settings
from internal.db.models import MediaItem
from internal.feishu.client import FeishuAppClient, FeishuPermissionError
from internal.metadata.poster import (
    _is_safe_remote_poster_url,
    _normalize_remote_poster_url,
    resolve_poster_file,
)

logger = get_logger("feishu_media")

_IMG_KEY_REDIS_PREFIX = "feishu:img_key:"
_IMG_BLOCKED_REDIS_PREFIX = "feishu:img_upload_blocked:"
_IMG_KEY_TTL_SECONDS = 7 * 24 * 3600
_IMG_BLOCKED_TTL_SECONDS = 600
_MAX_REMOTE_BYTES = 4 * 1024 * 1024
_LOCAL_CACHE_MAX_SIZE = 256

# (app_id, source_digest) -> (img_key, expires_monotonic)
_LOCAL_IMG_KEY_CACHE: OrderedDict[tuple[str, str], tuple[str, float]] = OrderedDict()
# app_id -> blocked_until_monotonic
_LOCAL_UPLOAD_BLOCKED: dict[str, float] = {}


def clear_feishu_media_caches() -> None:
    """Clear in-process Feishu image caches and permission circuit breakers (for tests)."""
    _LOCAL_IMG_KEY_CACHE.clear()
    _LOCAL_UPLOAD_BLOCKED.clear()


def _source_digest(marker: str) -> str:
    return hashlib.sha256(marker.encode("utf-8")).hexdigest()[:24]


async def _is_upload_blocked(app_id: str, *, use_redis: bool = True) -> bool:
    now = time.monotonic()
    until = _LOCAL_UPLOAD_BLOCKED.get(app_id, 0.0)
    if until > now:
        return True
    if until > 0.0:
        _LOCAL_UPLOAD_BLOCKED.pop(app_id, None)
    if not use_redis:
        return False
    try:
        redis = await get_redis_client()
        if redis is not None and await redis.exists(f"{_IMG_BLOCKED_REDIS_PREFIX}{app_id}"):
            _LOCAL_UPLOAD_BLOCKED[app_id] = now + 60.0
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


async def _mark_upload_blocked(app_id: str, reason: str, *, use_redis: bool = True) -> None:
    _LOCAL_UPLOAD_BLOCKED[app_id] = time.monotonic() + _IMG_BLOCKED_TTL_SECONDS
    logger.warning(
        "Feishu image upload temporarily muted for %ds (app_id=%s): %s. "
        "Enable 'im:resource' permission in Feishu Open Platform for poster & QR images.",
        _IMG_BLOCKED_TTL_SECONDS,
        app_id,
        reason,
    )
    if not use_redis:
        return
    try:
        redis = await get_redis_client()
        if redis is not None:
            await redis.set(
                f"{_IMG_BLOCKED_REDIS_PREFIX}{app_id}",
                "1",
                ex=_IMG_BLOCKED_TTL_SECONDS,
            )
    except Exception:  # noqa: BLE001
        pass


async def _get_cached_img_key(app_id: str, digest: str, *, use_redis: bool = True) -> str | None:
    key = (app_id, digest)
    now = time.monotonic()
    hit = _LOCAL_IMG_KEY_CACHE.get(key)
    if hit is not None:
        if hit[1] > now:
            _LOCAL_IMG_KEY_CACHE.move_to_end(key)
            return hit[0]
        _LOCAL_IMG_KEY_CACHE.pop(key, None)
    if not use_redis:
        return None
    try:
        redis = await get_redis_client()
        if redis is not None:
            raw = await redis.get(f"{_IMG_KEY_REDIS_PREFIX}{app_id}:{digest}")
            if raw:
                img_key = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
                if img_key:
                    _put_local_img_key(app_id, digest, img_key)
                    return img_key
    except Exception:  # noqa: BLE001
        pass
    return None


def _put_local_img_key(app_id: str, digest: str, img_key: str) -> None:
    key = (app_id, digest)
    _LOCAL_IMG_KEY_CACHE[key] = (img_key, time.monotonic() + min(_IMG_KEY_TTL_SECONDS, 3600))
    _LOCAL_IMG_KEY_CACHE.move_to_end(key)
    while len(_LOCAL_IMG_KEY_CACHE) > _LOCAL_CACHE_MAX_SIZE:
        _LOCAL_IMG_KEY_CACHE.popitem(last=False)


async def _set_cached_img_key(app_id: str, digest: str, img_key: str, *, use_redis: bool = True) -> None:
    _put_local_img_key(app_id, digest, img_key)
    if not use_redis:
        return
    try:
        redis = await get_redis_client()
        if redis is not None:
            await redis.set(
                f"{_IMG_KEY_REDIS_PREFIX}{app_id}:{digest}",
                img_key,
                ex=_IMG_KEY_TTL_SECONDS,
            )
    except Exception:  # noqa: BLE001
        pass


def _compress_poster_bytes_sync(raw: bytes) -> tuple[bytes, str, str] | None:
    """Validate and resize poster bytes to a compact JPEG suitable for Feishu cards."""
    if not raw or len(raw) > _MAX_REMOTE_BYTES:
        return None
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(raw)) as img:
            img = ImageOps.exif_transpose(img)
            if img.width > 360:
                ratio = 360 / float(img.width)
                img = img.resize(
                    (360, max(1, int(round(img.height * ratio)))),
                    Image.Resampling.LANCZOS,
                )
            if img.mode != "RGB":
                img = img.convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=84, optimize=True)
            data = buf.getvalue()
        return (data, "poster.jpg", "image/jpeg") if data else None
    except Exception:  # noqa: BLE001
        if raw.startswith(b"\xff\xd8\xff"):
            return (raw, "poster.jpg", "image/jpeg")
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return (raw, "poster.png", "image/png")
        if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            return (raw, "poster.webp", "image/webp")
        return None


async def _fetch_remote_poster_bytes(
    poster_path: str,
    *,
    timeout: float = 3.5,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[bytes, str, str] | None:
    remote_url = _normalize_remote_poster_url(poster_path, "card")
    if not remote_url or not _is_safe_remote_poster_url(remote_url):
        return None
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=min(timeout, 2.5)),
            follow_redirects=False,
            transport=transport,
            headers={"User-Agent": "StreamWeave/1.0"},
        ) as client:
            resp = await client.get(remote_url)
            resp.raise_for_status()
            ctype = (resp.headers.get("content-type") or "").lower()
            if ctype and not ctype.startswith("image/"):
                return None
            if len(resp.content) > _MAX_REMOTE_BYTES:
                return None
            return await asyncio.to_thread(_compress_poster_bytes_sync, resp.content)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Feishu remote poster fetch skipped (%s): %s", poster_path, exc)
        return None


async def resolve_and_upload_poster_key(
    client: FeishuAppClient,
    *,
    db: AsyncSession | None = None,
    settings: Settings | None = None,
    media_item_id: str | None = None,
    media_item: MediaItem | None = None,
    poster_path: str | None = None,
    timeout: float = 3.5,
    image_transport: httpx.AsyncBaseTransport | None = None,
) -> str | None:
    """Resolve a poster locally or from TMDB, upload to Feishu, and cache its img_key.

    Never raises: missing permissions, timeouts, or bad images gracefully degrade to ``None``.
    """
    app_id = client.app_id
    if not app_id:
        return None
    # Skip Redis when running under mock transport tests so test cases stay isolated.
    use_redis = client.transport is None and image_transport is None
    if await _is_upload_blocked(app_id, use_redis=use_redis):
        return None

    item = media_item
    if item is None and media_item_id and db is not None:
        try:
            item = await db.get(MediaItem, media_item_id)
        except Exception:  # noqa: BLE001
            item = None

    effective_poster_path = (poster_path or (item.poster_path if item is not None else None) or "").strip()
    cache_marker = ""
    if item is not None:
        cache_marker = f"item:{item.id}:{effective_poster_path}"
    elif effective_poster_path:
        cache_marker = f"path:{effective_poster_path}"
    else:
        return None

    digest = _source_digest(cache_marker)
    cached = await _get_cached_img_key(app_id, digest, use_redis=use_redis)
    if cached:
        return cached

    async def _resolve_and_upload() -> str | None:
        img_payload: tuple[bytes, str, str] | None = None

        # 1. Local-first poster resolution when we have a catalog MediaItem
        if item is not None and (settings is not None or db is not None):
            try:
                eff_settings = settings or await get_effective_settings(db)  # type: ignore[arg-type]
                resolved = await resolve_poster_file(
                    db,  # type: ignore[arg-type]
                    eff_settings,
                    item,
                    size="card",
                    transport=image_transport,
                )
                if resolved is not None:
                    file_path, media_type, _ = resolved
                    raw = await asyncio.to_thread(file_path.read_bytes)
                    if raw:
                        img_payload = (raw, file_path.name or "poster.jpg", media_type or "image/jpeg")
            except Exception as exc:  # noqa: BLE001
                logger.debug("Local poster resolve skipped item=%s: %s", item.id, exc)

        # 2. Remote fallback (e.g. un-ingested TMDB search candidate or uncached poster_path)
        if img_payload is None and effective_poster_path:
            img_payload = await _fetch_remote_poster_bytes(
                effective_poster_path,
                timeout=max(1.5, timeout - 0.5),
                transport=image_transport,
            )

        if img_payload is None:
            return None

        raw_bytes, filename, content_type = img_payload
        try:
            img_key = await client.upload_image(
                raw_bytes,
                filename=filename,
                content_type=content_type,
                timeout=max(2.0, timeout),
            )
            await _set_cached_img_key(app_id, digest, img_key, use_redis=use_redis)
            return img_key
        except FeishuPermissionError as exc:
            await _mark_upload_blocked(app_id, str(exc), use_redis=use_redis)
            return None
        except Exception as exc:  # noqa: BLE001
            logger.debug("Feishu poster upload skipped: %s", exc)
            return None

    try:
        async with asyncio.timeout(max(1.0, float(timeout))):
            return await _resolve_and_upload()
    except TimeoutError:
        logger.debug("Feishu poster upload timed out after %.1fs", timeout)
        return None
    except Exception:  # noqa: BLE001
        return None


def render_qr_png_bytes(
    text: str,
    *,
    box_size: int = 10,
    quiet_zone: int = 4,
) -> bytes:
    """Render a UTF-8 string into a crisp high-contrast PNG QR code for Feishu cards."""
    from PIL import Image, ImageDraw
    from internal.common.qrcode_svg import encode_qr_matrix

    matrix = encode_qr_matrix(text)
    size = len(matrix)
    scale = max(4, int(box_size))
    border = max(2, int(quiet_zone))
    total_px = (size + border * 2) * scale

    img = Image.new("RGB", (total_px, total_px), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    dark = (17, 24, 39)
    for r, row in enumerate(matrix):
        y0 = (r + border) * scale
        y1 = y0 + scale - 1
        c = 0
        while c < size:
            if row[c]:
                start = c
                while c < size and row[c]:
                    c += 1
                x0 = (start + border) * scale
                x1 = (c + border) * scale - 1
                draw.rectangle((x0, y0, x1, y1), fill=dark)
            else:
                c += 1

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


async def upload_qr_image_key(
    client: FeishuAppClient,
    text: str,
    *,
    filename: str = "douban_qr.png",
    timeout: float = 8.0,
) -> str:
    """Encode ``text`` into a PNG QR code and upload it to Feishu IM."""
    png_bytes = await asyncio.to_thread(render_qr_png_bytes, text)
    return await client.upload_image(
        png_bytes,
        filename=filename,
        content_type="image/png",
        timeout=timeout,
    )
