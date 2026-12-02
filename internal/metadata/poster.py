"""Local-first media poster resolution, thumbnail generation, and safe remote caching."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import mimetypes
import re
import time
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlparse

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.paths import atomic_write_bytes
from internal.config.settings import Settings
from internal.db.models import MediaItem
from internal.generator.catalog_generator import CatalogGenerator

logger = logging.getLogger(__name__)

PosterSize = Literal["thumb", "card", "original"]

_TARGET_WIDTHS: dict[str, int] = {
    "thumb": 160,
    "card": 360,
}
_LOCAL_FILENAMES = (
    "poster.jpg",
    "poster.jpeg",
    "poster.png",
    "poster.webp",
    "folder.jpg",
    "folder.jpeg",
    "folder.png",
    "folder.webp",
)
_TMDB_URL_RE = re.compile(
    r"^(https?://image\.tmdb\.org/t/p/)(?:original|w\d+)(/.+)$",
    re.IGNORECASE,
)
_ALLOWED_REMOTE_HOSTS = (
    "image.tmdb.org",
)
_ALLOWED_REMOTE_SUFFIXES = (
    ".doubanio.com",
    ".tmdb.org",
)
_MAX_REMOTE_BYTES = 8 * 1024 * 1024
_SKIP_RESIZE_BYTES = 100 * 1024
_REMOTE_FAIL_TTL_SECONDS = 300.0

_REMOTE_LOCKS: dict[str, asyncio.Lock] = {}
_REMOTE_FAILURES: dict[str, float] = {}


def sign_poster_item(item_id: str, secret_key: str) -> str:
    """Create a scoped, read-only HMAC signature valid only for one media poster."""
    digest = hmac.new(
        secret_key.encode("utf-8"),
        f"poster:v1:{item_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return digest[:24]


def verify_poster_signature(item_id: str, sig: str | None, secret_key: str) -> bool:
    if not sig:
        return False
    expected = sign_poster_item(item_id, secret_key)
    return hmac.compare_digest(sig.strip(), expected)


def _item_hash(item_id: str) -> str:
    return hashlib.sha256(item_id.encode("utf-8")).hexdigest()[:24]


def _poster_version(item: MediaItem) -> str:
    meta = _parse_meta(item.extra_meta)
    marker = f"{item.poster_path or ''}|{meta.get('artwork_cached', '')}"
    return hashlib.sha256(marker.encode("utf-8")).hexdigest()[:8]


def _parse_meta(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def build_poster_url(
    item: MediaItem,
    settings: Settings,
    *,
    size: PosterSize = "card",
    force: bool = False,
) -> str | None:
    """Return a signed local-first poster URL when artwork is likely available."""
    meta = _parse_meta(item.extra_meta)
    has_hint = bool((item.poster_path or "").strip()) or bool(meta.get("artwork_cached"))
    if not force and not has_hint:
        return None
    sig = sign_poster_item(item.id, settings.secret_key)
    ver = _poster_version(item)
    return f"/api/v1/media/items/{quote(item.id, safe='')}/poster?w={size}&v={ver}&sig={sig}"


def _cache_dir(settings: Settings) -> Path:
    root = Path(settings.media_library_path).expanduser().resolve()
    return root / ".cache" / "posters"


def _find_local_strm_poster(
    session: AsyncSession,
    settings: Settings,
    item: MediaItem,
) -> Path | None:
    try:
        generator = CatalogGenerator(session, settings)
        folder = generator._artwork_folder(item)
    except Exception:  # noqa: BLE001
        return None
    if not folder.is_dir():
        return None
    for name in _LOCAL_FILENAMES:
        candidate = folder / name
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        except OSError:
            continue
    return None


def _media_type_for_path(path: Path) -> str:
    guessed, _ = mimetypes.guess_type(path.name)
    if guessed and guessed.startswith("image/"):
        return guessed
    return "image/jpeg"


def _resize_to_cache_sync(source: Path, cache_root: Path, item_hash: str, size: PosterSize) -> Path:
    if size == "original":
        return source
    target_width = _TARGET_WIDTHS.get(size)
    if not target_width:
        return source
    try:
        stat = source.stat()
    except OSError:
        return source
    if stat.st_size <= _SKIP_RESIZE_BYTES:
        return source

    cache_name = f"{item_hash}_{size}_{int(stat.st_mtime)}_{stat.st_size}.jpg"
    cache_path = cache_root / cache_name
    try:
        if cache_path.is_file() and cache_path.stat().st_size > 0:
            return cache_path
    except OSError:
        pass

    try:
        from PIL import Image, ImageOps
    except ImportError:
        return source

    try:
        with Image.open(source) as img:
            img = ImageOps.exif_transpose(img)
            if img.width <= target_width and stat.st_size <= _SKIP_RESIZE_BYTES * 2:
                return source
            if img.width > target_width:
                ratio = target_width / float(img.width)
                target_height = max(1, int(round(img.height * ratio)))
                img = img.resize((target_width, target_height), Image.Resampling.LANCZOS)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            elif img.mode == "L":
                img = img.convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=84, optimize=True, progressive=True)
            data = buf.getvalue()
        if not data:
            return source
        cache_root.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(cache_path, data)
        # Clean stale cached thumbnails for the same item and size bucket.
        prefix = f"{item_hash}_{size}_"
        for old in cache_root.glob(f"{prefix}*.jpg"):
            if old != cache_path:
                try:
                    old.unlink(missing_ok=True)
                except OSError:
                    pass
        return cache_path
    except Exception as exc:  # noqa: BLE001
        logger.debug("Poster thumbnail resize skipped for %s: %s", source, exc)
        return source


def _normalize_remote_poster_url(poster_path: str | None, size: PosterSize) -> str | None:
    raw = (poster_path or "").strip()
    if not raw:
        return None
    tmdb_size = "w185" if size == "thumb" else "w342"
    if raw.startswith(("http://", "https://")):
        match = _TMDB_URL_RE.match(raw)
        if match:
            return f"{match.group(1)}{tmdb_size}{match.group(2)}"
        return raw
    normalized = raw if raw.startswith("/") else f"/{raw}"
    return f"https://image.tmdb.org/t/p/{tmdb_size}{normalized}"


def _is_safe_remote_poster_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in {"localhost", "127.0.0.1", "::1"}:
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return False
    except ValueError:
        pass
    if host in _ALLOWED_REMOTE_HOSTS:
        return True
    return any(host.endswith(suffix) for suffix in _ALLOWED_REMOTE_SUFFIXES)


def _validate_and_store_remote_bytes_sync(raw: bytes, target: Path) -> Path | None:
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
            img.save(buf, format="JPEG", quality=84, optimize=True, progressive=True)
            encoded = buf.getvalue()
        if not encoded:
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, encoded)
        return target
    except ImportError:
        # Fallback basic magic check when Pillow is unavailable.
        if not (
            raw.startswith(b"\xff\xd8\xff")
            or raw.startswith(b"\x89PNG\r\n\x1a\n")
            or (raw[:4] == b"RIFF" and raw[8:12] == b"WEBP")
        ):
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, raw)
        return target
    except Exception:  # noqa: BLE001
        return None


def _get_item_lock(item_id: str) -> asyncio.Lock:
    lock = _REMOTE_LOCKS.get(item_id)
    if lock is None:
        if len(_REMOTE_LOCKS) > 512:
            _REMOTE_LOCKS.clear()
        lock = asyncio.Lock()
        _REMOTE_LOCKS[item_id] = lock
    return lock


async def resolve_poster_file(
    session: AsyncSession,
    settings: Settings,
    item: MediaItem,
    *,
    size: PosterSize = "card",
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[Path, str, str] | None:
    """Resolve poster file locally first, falling back to a single cached remote fetch.

    Returns ``(file_path, media_type, source_kind)`` where ``source_kind`` is one of
    ``local-strm``, ``local-cache``, or ``remote-cached``.
    """
    cache_root = _cache_dir(settings)
    hashed = _item_hash(item.id)

    # 1. Prefer existing local STRM directory poster.jpg (zero outbound traffic).
    local_source = await asyncio.to_thread(_find_local_strm_poster, session, settings, item)
    if local_source is not None:
        served = await asyncio.to_thread(
            _resize_to_cache_sync, local_source, cache_root, hashed, size
        )
        return served, _media_type_for_path(served), "local-strm"

    # 2. Check local remote-fallback cache before touching the network.
    ver = _poster_version(item)
    remote_cache = cache_root / f"{hashed}_remote_{ver}.jpg"
    if await asyncio.to_thread(
        lambda: remote_cache.is_file() and remote_cache.stat().st_size > 0
    ):
        served = await asyncio.to_thread(
            _resize_to_cache_sync, remote_cache, cache_root, hashed, size
        )
        return served, _media_type_for_path(served), "local-cache"

    # 3. Last resort: fetch compact thumbnail once and persist it locally.
    remote_url = _normalize_remote_poster_url(item.poster_path, "card")
    if not remote_url or not _is_safe_remote_poster_url(remote_url):
        return None

    now = time.monotonic()
    failed_at = _REMOTE_FAILURES.get(item.id)
    if failed_at and now - failed_at < _REMOTE_FAIL_TTL_SECONDS:
        return None

    lock = _get_item_lock(item.id)
    async with lock:
        if await asyncio.to_thread(
            lambda: remote_cache.is_file() and remote_cache.stat().st_size > 0
        ):
            served = await asyncio.to_thread(
                _resize_to_cache_sync, remote_cache, cache_root, hashed, size
            )
            return served, _media_type_for_path(served), "local-cache"

        failed_at = _REMOTE_FAILURES.get(item.id)
        if failed_at and time.monotonic() - failed_at < _REMOTE_FAIL_TTL_SECONDS:
            return None

        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(8.0, connect=5.0),
                follow_redirects=False,
                transport=transport,
                headers={"User-Agent": "StreamWeave/1.0"},
            ) as client:
                response = await client.get(remote_url)
                response.raise_for_status()
                content_type = (response.headers.get("content-type") or "").lower()
                if content_type and not content_type.startswith("image/"):
                    raise ValueError(f"unexpected content-type: {content_type}")
                if len(response.content) > _MAX_REMOTE_BYTES:
                    raise ValueError("poster response exceeded size limit")
                stored = await asyncio.to_thread(
                    _validate_and_store_remote_bytes_sync, response.content, remote_cache
                )
        except Exception as exc:  # noqa: BLE001
            _REMOTE_FAILURES[item.id] = time.monotonic()
            logger.debug("Remote poster fallback failed item=%s: %s", item.id, exc)
            return None

        if stored is None:
            _REMOTE_FAILURES[item.id] = time.monotonic()
            return None

        _REMOTE_FAILURES.pop(item.id, None)
        served = await asyncio.to_thread(
            _resize_to_cache_sync, stored, cache_root, hashed, size
        )
        return served, _media_type_for_path(served), "remote-cached"
