"""Sanitized seed bundle inspection, resumable download, and artwork extraction.

A seed bundle lives inside either:

- a fixed public Quark share folder (``https://pan.quark.cn/s/...``), or
- an HTTP/HTTPS directory URL (e.g. ``https://mirror.example.com/seed/`` for local
  testing or self-hosted mirrors).

Inside the root folder, files may be placed directly or organized inside
versioned subfolders such as ``v1.0/``, ``1.0/``, ``v1.1/``, ``1.2/`` — when
versioned subfolders are present, the highest semantic version is automatically
selected.  Each version folder contains up to three files:

1. ``manifest.json`` — version metadata, item counts, byte sizes, and SHA-256 digests.
2. ``streamweave-catalog.swsnap.gz`` — sanitized catalog snapshot (NDJSON+gzip).
3. ``streamweave-artwork.swart.tar`` — uncompressed tar archive of verified poster,
   fanart, season poster, and episode still images keyed by ``v1/<media_type>/<tmdb_id>/...``.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import errno
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shutil
import tarfile
import time
from typing import Any, Awaitable, Callable, Literal
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from adapters.quark.base import Source
from adapters.quark.direct import DirectQuarkAdapter
from internal.catalog.snapshot import sanitize_public_share_url
from internal.common.logging import get_logger
from internal.common.paths import (
    atomic_write_bytes,
    ensure_within,
    episode_basename,
    season_folder,
)
from internal.config.settings import Settings
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    ItemStatus,
    MediaEpisode,
    MediaItem,
    MediaType,
)
from internal.discovery.hot_targets import DOUBAN_VARIETY_COLLECTION
from internal.generator.catalog_generator import CatalogGenerator

logger = get_logger(__name__)

# Official default Quark public share folder URL (leave empty until maintainer publishes v1).
DEFAULT_SEED_BUNDLE_SHARE_URL = ""

SEED_BUNDLE_FORMAT = "streamweave-seed-bundle"
SEED_BUNDLE_VERSION = 1
SEED_MANIFEST_FILENAME = "manifest.json"
SEED_VERSIONS_INDEX_FILENAME = "versions.json"
MAX_MANIFEST_BYTES = 1 * 1024 * 1024  # 1 MiB
MAX_DIRECTORY_HTML_BYTES = 512 * 1024  # 512 KiB
MAX_ARTWORK_IMAGE_BYTES = 8 * 1024 * 1024  # 8 MiB per image
TEMP_QUARK_SPACE_MARGIN_BYTES = 200 * 1024 * 1024  # 200 MiB headroom
LOCAL_META_SPACE_MARGIN_BYTES = 256 * 1024 * 1024  # 256 MiB headroom
LOCAL_ARTWORK_SPACE_MARGIN_BYTES = 1024 * 1024 * 1024  # 1 GiB headroom

# Conservative speed estimates for UX guidance only (bytes/sec).
VIP_ESTIMATED_SPEED_BPS = 15 * 1024 * 1024  # ~15 MB/s
NON_VIP_ESTIMATED_SPEED_BPS = 200 * 1024  # ~200 KB/s
DIRECT_HTTP_ESTIMATED_SPEED_BPS = 50 * 1024 * 1024  # ~50 MB/s (LAN / direct mirror)

SeedSourceType = Literal["quark", "http"]

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$", re.I)
_SAFE_ARCHIVE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_VERSION_DIR_RE = re.compile(r"^[vV]?(\d+(?:\.\d+){0,3})$")
_ITEM_ARTWORK_MEMBER_RE = re.compile(
    r"^v1/(movie|tv|anime|documentary)/([A-Za-z0-9_-]{1,64})/"
    r"(poster|fanart|backdrop|season\d{1,2}-poster)\.(jpg|jpeg|png|webp)$",
    re.I,
)
_EPISODE_THUMB_MEMBER_RE = re.compile(
    r"^v1/(movie|tv|anime|documentary)/([A-Za-z0-9_-]{1,64})/"
    r"thumbs/S(\d{1,2})E(\d{1,4})\.(jpg|jpeg|png|webp)$",
    re.I,
)


class SeedBundleError(RuntimeError):
    """Base error for seed bundle inspection, download, or extraction."""


class InsufficientQuarkSpaceError(SeedBundleError):
    """Raised when the user's personal Quark drive lacks space for a temporary transfer."""

    def __init__(self, required_bytes: int, free_bytes: int, filename: str) -> None:
        self.required_bytes = required_bytes
        self.free_bytes = free_bytes
        self.filename = filename
        req_mb = round(required_bytes / (1024 * 1024), 1)
        free_mb = round(free_bytes / (1024 * 1024), 1)
        super().__init__(
            f"夸克个人网盘剩余空间不足：下载 {filename} 需要至少 {req_mb} MB 临时空间，"
            f"当前仅剩 {free_mb} MB。请清理网盘空间后重试。"
        )


def _fmt_space_gb(num_bytes: int) -> str:
    gb = num_bytes / (1024 * 1024 * 1024)
    if gb >= 1.0:
        return f"{gb:.1f} GB"
    mb = num_bytes / (1024 * 1024)
    return f"{max(1.0, mb):.0f} MB"


class InsufficientLocalSpaceError(SeedBundleError):
    """Raised when local disk lacks space to download and/or extract a seed bundle."""

    def __init__(
        self,
        required_bytes: int,
        free_bytes: int,
        filename: str,
        *,
        stage_label: str = "下载并解压",
        target_path: Path | None = None,
    ) -> None:
        self.required_bytes = required_bytes
        self.free_bytes = free_bytes
        self.filename = filename
        self.target_path = target_path
        super().__init__(
            f"本机磁盘剩余空间不足：{stage_label} {filename} 预计需要约 "
            f"{_fmt_space_gb(required_bytes)} 可用空间，当前仅剩 {_fmt_space_gb(free_bytes)}。"
            "请先清理或扩容磁盘，或先选择「仅下载元数据包」（不含图片包）。"
        )


def _existing_ancestor(path: Path) -> Path:
    cur = Path(path).expanduser()
    while not cur.exists() and cur.parent != cur:
        cur = cur.parent
    return cur


def get_local_free_bytes(path: Path) -> int | None:
    """Return available bytes on the filesystem containing ``path``."""
    try:
        anchor = _existing_ancestor(path)
        return int(shutil.disk_usage(anchor).free)
    except OSError:
        return None


def _paths_same_filesystem(path_a: Path, path_b: Path) -> bool:
    try:
        return os.stat(_existing_ancestor(path_a)).st_dev == os.stat(_existing_ancestor(path_b)).st_dev
    except OSError:
        return True


def estimate_artwork_extracted_bytes(filename: str, archive_size_bytes: int) -> int:
    """Estimate extracted disk footprint for a ``.swart.tar`` / ``.swart.tar.gz`` archive."""
    if archive_size_bytes <= 0:
        return 0
    low = (filename or "").lower()
    if low.endswith(".gz"):
        return int(round(archive_size_bytes * 1.25))
    # Uncompressed tar contains small 512-byte headers per image; extracted files are ~size_bytes.
    return int(archive_size_bytes)


def check_local_disk_space_for_entry(
    *,
    entry: SeedFileEntry,
    dest_path: Path,
    media_root: Path | None = None,
    include_extract: bool = False,
) -> None:
    """Verify local filesystem has sufficient free space before downloading/extracting ``entry``."""
    size = max(0, int(entry.size_bytes or 0))
    if size <= 0:
        return

    dest_path = Path(dest_path)
    part_path = dest_path.with_suffix(dest_path.suffix + ".part")
    already_on_disk = 0
    if dest_path.is_file():
        already_on_disk = dest_path.stat().st_size
    elif part_path.is_file():
        already_on_disk = part_path.stat().st_size
    remaining_dl = max(0, size - already_on_disk)

    is_artwork = entry.kind == "artwork"
    margin = LOCAL_ARTWORK_SPACE_MARGIN_BYTES if is_artwork else LOCAL_META_SPACE_MARGIN_BYTES
    extract_need = (
        estimate_artwork_extracted_bytes(entry.filename, size)
        if (is_artwork and include_extract)
        else 0
    )

    dl_free = get_local_free_bytes(dest_path.parent)
    if media_root is not None and extract_need > 0:
        same_fs = _paths_same_filesystem(dest_path.parent, media_root)
        if same_fs:
            peak_required = remaining_dl + extract_need + margin
            if dl_free is not None and dl_free < peak_required:
                raise InsufficientLocalSpaceError(
                    peak_required,
                    dl_free,
                    entry.filename,
                    stage_label="下载并解压",
                    target_path=dest_path.parent,
                )
            return
        media_free = get_local_free_bytes(media_root)
        if dl_free is not None and dl_free < (remaining_dl + LOCAL_META_SPACE_MARGIN_BYTES):
            raise InsufficientLocalSpaceError(
                remaining_dl + LOCAL_META_SPACE_MARGIN_BYTES,
                dl_free,
                entry.filename,
                stage_label="下载缓存",
                target_path=dest_path.parent,
            )
        if media_free is not None and media_free < (extract_need + margin):
            raise InsufficientLocalSpaceError(
                extract_need + margin,
                media_free,
                entry.filename,
                stage_label="解压图片至媒体库目录",
                target_path=media_root,
            )
        return

    required = remaining_dl + margin
    if dl_free is not None and dl_free < required:
        raise InsufficientLocalSpaceError(
            required,
            dl_free,
            entry.filename,
            stage_label="下载",
            target_path=dest_path.parent,
        )


def detect_image_extension(prefix: bytes) -> str | None:
    """Validate image magic bytes and return canonical extension or ``None``."""
    if len(prefix) < 12:
        return None
    if prefix.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if prefix.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if prefix[:4] == b"RIFF" and prefix[8:12] == b"WEBP":
        return ".webp"
    return None


@dataclass
class SeedFileEntry:
    kind: Literal["manifest", "metadata", "artwork"]
    filename: str
    size_bytes: int
    sha256: str | None = None
    fid: str = ""
    parent_id: str = "0"
    share_fid_token: str = ""
    download_url: str = ""
    version_label: str | None = None
    includes_episode_thumbs: bool | None = None

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "size_mb": round(self.size_bytes / (1024 * 1024), 2),
            "sha256_prefix": self.sha256[:16] if self.sha256 else None,
            "available": bool((self.fid and self.share_fid_token) or self.download_url),
            **(
                {"version_label": self.version_label}
                if self.version_label is not None
                else {}
            ),
            **(
                {"includes_episode_thumbs": self.includes_episode_thumbs}
                if self.includes_episode_thumbs is not None
                else {}
            ),
        }


@dataclass
class SeedManifest:
    format: str
    version: int
    generated_at: str | None
    label: str
    counts: dict[str, int] = field(default_factory=dict)
    metadata_filename: str | None = None
    metadata_size_bytes: int | None = None
    metadata_sha256: str | None = None
    artwork_filename: str | None = None
    artwork_size_bytes: int | None = None
    artwork_sha256: str | None = None
    artwork_includes_episode_thumbs: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "version": self.version,
            "generated_at": self.generated_at,
            "label": self.label,
            "counts": self.counts,
            "artwork_includes_episode_thumbs": self.artwork_includes_episode_thumbs,
        }


@dataclass
class SeedInspection:
    share_url: str
    pwd_id: str
    stoken: str
    manifest: SeedManifest | None
    manifest_entry: SeedFileEntry | None
    metadata_entry: SeedFileEntry | None
    artwork_entry: SeedFileEntry | None
    source_type: SeedSourceType = "quark"
    selected_version: str | None = None
    available_versions: list[str] = field(default_factory=list)
    artwork_version: str | None = None
    warnings: list[str] = field(default_factory=list)

    def to_public_dict(
        self,
        *,
        free_bytes: int | None = None,
        local_download_free_bytes: int | None = None,
        local_media_free_bytes: int | None = None,
        local_same_fs: bool = True,
    ) -> dict[str, Any]:
        meta_bytes = self.metadata_entry.size_bytes if self.metadata_entry else 0
        art_bytes = self.artwork_entry.size_bytes if self.artwork_entry else 0
        total_bytes = meta_bytes + art_bytes
        max_single_bytes = max(meta_bytes, art_bytes)

        def _eta(size: int, speed: int) -> int:
            if size <= 0 or speed <= 0:
                return 0
            return max(1, int(round(size / speed)))

        is_http = self.source_type == "http"
        enough_for_meta = (
            None
            if is_http or free_bytes is None or meta_bytes <= 0
            else free_bytes >= meta_bytes + TEMP_QUARK_SPACE_MARGIN_BYTES
        )
        enough_for_full = (
            None
            if is_http or free_bytes is None or max_single_bytes <= 0
            else free_bytes >= max_single_bytes + TEMP_QUARK_SPACE_MARGIN_BYTES
        )

        # Local disk space estimation (download + extraction peak)
        local_req_meta = (meta_bytes + LOCAL_META_SPACE_MARGIN_BYTES) if meta_bytes > 0 else 0
        art_extract_bytes = (
            estimate_artwork_extracted_bytes(self.artwork_entry.filename, art_bytes)
            if self.artwork_entry and art_bytes > 0
            else 0
        )
        if local_same_fs:
            local_req_art = (
                art_bytes + art_extract_bytes + LOCAL_ARTWORK_SPACE_MARGIN_BYTES
                if art_bytes > 0
                else 0
            )
            local_req_full = max(local_req_meta, local_req_art)
            local_enough_meta = (
                None
                if local_download_free_bytes is None or local_req_meta <= 0
                else local_download_free_bytes >= local_req_meta
            )
            local_enough_art = (
                None
                if local_download_free_bytes is None or local_req_art <= 0
                else local_download_free_bytes >= local_req_art
            )
            local_enough_full = (
                None
                if local_download_free_bytes is None or local_req_full <= 0
                else local_download_free_bytes >= local_req_full
            )
        else:
            local_req_art = (art_extract_bytes + LOCAL_ARTWORK_SPACE_MARGIN_BYTES) if art_bytes > 0 else 0
            local_req_full = local_req_art or local_req_meta
            local_enough_meta = (
                None
                if local_download_free_bytes is None or local_req_meta <= 0
                else local_download_free_bytes >= local_req_meta
            )
            dl_ok_art = (
                True
                if local_download_free_bytes is None or art_bytes <= 0
                else local_download_free_bytes >= (art_bytes + LOCAL_META_SPACE_MARGIN_BYTES)
            )
            media_ok_art = (
                True
                if local_media_free_bytes is None or local_req_art <= 0
                else local_media_free_bytes >= local_req_art
            )
            local_enough_art = (
                None
                if (local_download_free_bytes is None and local_media_free_bytes is None) or art_bytes <= 0
                else (dl_ok_art and media_ok_art)
            )
            local_enough_full = (
                local_enough_art
                if art_bytes > 0
                else local_enough_meta
            )

        return {
            "share_url": self.share_url,
            "source_type": self.source_type,
            "selected_version": self.selected_version,
            "available_versions": list(self.available_versions),
            "artwork_version": self.artwork_version,
            "manifest": self.manifest.to_dict() if self.manifest else None,
            "metadata": self.metadata_entry.to_public_dict() if self.metadata_entry else None,
            "artwork": self.artwork_entry.to_public_dict() if self.artwork_entry else None,
            "total_bytes": total_bytes,
            "total_mb": round(total_bytes / (1024 * 1024), 2),
            "required_temp_quark_bytes": (
                0
                if is_http or max_single_bytes <= 0
                else max_single_bytes + TEMP_QUARK_SPACE_MARGIN_BYTES
            ),
            "enough_space_for_metadata": enough_for_meta,
            "enough_space_for_full": enough_for_full,
            "local_free_bytes": local_download_free_bytes,
            "local_media_free_bytes": local_media_free_bytes,
            "local_required_bytes_for_metadata": local_req_meta,
            "local_required_bytes_for_artwork": local_req_art,
            "local_required_bytes_for_full": local_req_full,
            "local_enough_space_for_metadata": local_enough_meta,
            "local_enough_space_for_artwork": local_enough_art,
            "local_enough_space_for_full": local_enough_full,
            "estimates": {
                "metadata_vip_seconds": _eta(meta_bytes, VIP_ESTIMATED_SPEED_BPS),
                "metadata_non_vip_seconds": _eta(meta_bytes, NON_VIP_ESTIMATED_SPEED_BPS),
                "metadata_direct_seconds": _eta(meta_bytes, DIRECT_HTTP_ESTIMATED_SPEED_BPS),
                "full_vip_seconds": _eta(total_bytes, VIP_ESTIMATED_SPEED_BPS),
                "full_non_vip_seconds": _eta(total_bytes, NON_VIP_ESTIMATED_SPEED_BPS),
                "full_direct_seconds": _eta(total_bytes, DIRECT_HTTP_ESTIMATED_SPEED_BPS),
                "artwork_vip_seconds": _eta(art_bytes, VIP_ESTIMATED_SPEED_BPS),
                "artwork_non_vip_seconds": _eta(art_bytes, NON_VIP_ESTIMATED_SPEED_BPS),
                "artwork_direct_seconds": _eta(art_bytes, DIRECT_HTTP_ESTIMATED_SPEED_BPS),
            },
            "warnings": list(self.warnings),
        }


@dataclass
class ArtworkExtractSummary:
    extracted: int = 0
    skipped_existing: int = 0
    skipped_unmatched: int = 0
    rejected_unsafe: int = 0
    updated_items: int = 0
    episode_thumbs_extracted: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "extracted": self.extracted,
            "skipped_existing": self.skipped_existing,
            "skipped_unmatched": self.skipped_unmatched,
            "rejected_unsafe": self.rejected_unsafe,
            "updated_items": self.updated_items,
            "episode_thumbs_extracted": self.episode_thumbs_extracted,
        }


def parse_version_folder_name(name: str) -> tuple[int, int, int, int] | None:
    """Parse a semantic version directory name like ``v1.0``, ``1.0``, ``1.1``, ``v1.2.3``.

    Returns a normalized 4-element integer tuple for numeric comparison, or
    ``None`` when ``name`` is not a version folder.
    """
    cleaned = str(name or "").strip().strip("/")
    m = _VERSION_DIR_RE.fullmatch(cleaned)
    if not m:
        return None
    parts = [int(p) for p in m.group(1).split(".")]
    if any(p < 0 or p > 99999 for p in parts):
        return None
    padded = (parts + [0, 0, 0, 0])[:4]
    return (padded[0], padded[1], padded[2], padded[3])


def _version_sort_key(name: str) -> tuple[tuple[int, int, int, int], int, str]:
    parsed = parse_version_folder_name(name) or (0, 0, 0, 0)
    # Prefer canonical ``v``-prefixed label only as a tie-breaker between e.g. v1.0 and 1.0.
    has_v = 1 if str(name).strip().lower().startswith("v") else 0
    return (parsed, has_v, str(name).strip())


def normalize_http_seed_url(raw_url: str) -> str:
    """Validate and canonicalize an HTTP/HTTPS seed directory URL."""
    raw = (raw_url or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        raise SeedBundleError(
            "无效的种子包链接，请填写夸克公开分享链接（https://pan.quark.cn/s/xxxx）"
            "或 HTTP/HTTPS 直链目录（如 https://mirror.example.com/seed/）"
        )
    parts = urlsplit(raw)
    scheme = (parts.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise SeedBundleError("仅支持夸克公开分享链接或 http:// / https:// 直链目录地址")
    if not parts.hostname:
        raise SeedBundleError("无效的 HTTP/HTTPS 种子源地址：缺少主机名")
    if parts.username is not None or parts.password is not None:
        raise SeedBundleError("种子源链接不允许内嵌账号或密码")
    try:
        port = parts.port
    except ValueError as exc:
        raise SeedBundleError("无效的 HTTP/HTTPS 种子源端口") from exc
    if port is not None and not (1 <= port <= 65535):
        raise SeedBundleError("无效的 HTTP/HTTPS 种子源端口")
    if parts.query or parts.fragment:
        raise SeedBundleError("HTTP/HTTPS 直链目录地址不支持附带查询参数或锚点，请填写干净的目录链接")

    path = parts.path or "/"
    if ".." in Path(path).parts:
        raise SeedBundleError("种子源路径不允许包含 .. 目录穿越片段")
    # If the user pasted a direct URL to manifest.json or versions.json, strip to parent directory.
    lower_path = path.lower()
    for leaf in (f"/{SEED_MANIFEST_FILENAME}", f"/{SEED_VERSIONS_INDEX_FILENAME}"):
        if lower_path.endswith(leaf):
            path = path[: -len(leaf)] or "/"
            break
    # Canonicalize trailing slash for directory URLs.
    if not path.endswith("/"):
        path = path + "/"
    return urlunsplit((scheme, parts.netloc, path, "", ""))


def classify_seed_source_url(raw_url: str) -> tuple[SeedSourceType, str]:
    """Return ``(source_type, canonical_url)`` for a Quark share URL or HTTP/HTTPS seed directory."""
    raw = (raw_url or "").strip()
    if not raw:
        raise SeedBundleError("种子源链接不能为空")
    clean_quark, _ = sanitize_public_share_url(raw)
    if clean_quark:
        return "quark", clean_quark
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    # Explicit pan.quark.cn URLs that failed sanitize_public_share_url are malformed Quark share links.
    if host.endswith("pan.quark.cn"):
        raise SeedBundleError(
            "无效的夸克分享链接，请填写形如 https://pan.quark.cn/s/xxxx 的公开分享地址"
        )
    return "http", normalize_http_seed_url(raw)


def resolve_seed_share_url(settings: Settings, override_url: str | None = None) -> str:
    """Return effective canonical seed source URL (Quark share or HTTP/HTTPS directory), or empty string."""
    raw = (
        (override_url or "").strip()
        or (settings.seed_bundle_share_url or "").strip()
        or DEFAULT_SEED_BUNDLE_SHARE_URL.strip()
    )
    if not raw:
        return ""
    _, canonical = classify_seed_source_url(raw)
    return canonical


def parse_manifest_payload(raw_bytes: bytes) -> SeedManifest:
    """Parse and strictly validate ``manifest.json`` bytes."""
    if len(raw_bytes) > MAX_MANIFEST_BYTES:
        raise SeedBundleError("manifest.json 体积超过 1 MB 安全限制")
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SeedBundleError(f"manifest.json 解析失败：{exc}") from exc
    if not isinstance(data, dict):
        raise SeedBundleError("manifest.json 根节点必须是 JSON 对象")
    fmt = str(data.get("format") or "").strip()
    if fmt != SEED_BUNDLE_FORMAT:
        raise SeedBundleError(f"不支持的种子包清单格式：{fmt or 'empty'}")
    version = int(data.get("version") or 0)
    if version != SEED_BUNDLE_VERSION:
        raise SeedBundleError(f"不支持的种子包版本：v{version}（当前仅支持 v{SEED_BUNDLE_VERSION}）")

    files = data.get("files") if isinstance(data.get("files"), dict) else {}

    def _parse_file_spec(obj: Any) -> tuple[str | None, int | None, str | None, bool]:
        if not isinstance(obj, dict):
            return None, None, None, True
        fname = str(obj.get("filename") or "").strip()
        if fname and not _SAFE_ARCHIVE_NAME_RE.fullmatch(fname):
            raise SeedBundleError(f"manifest.json 中包含非法文件名：{fname}")
        raw_size = obj.get("size_bytes")
        size_val = int(raw_size) if raw_size is not None and int(raw_size) >= 0 else None
        raw_sha = str(obj.get("sha256") or "").strip().lower()
        sha_val: str | None = None
        if raw_sha:
            if not _SHA256_RE.fullmatch(raw_sha):
                raise SeedBundleError(f"manifest.json 中 {fname or '文件'} 的 sha256 格式无效")
            sha_val = raw_sha
        inc_thumbs = bool(obj.get("includes_episode_thumbs", True))
        return (fname or None), size_val, sha_val, inc_thumbs

    meta_name, meta_size, meta_sha, _ = _parse_file_spec(files.get("metadata"))
    art_name, art_size, art_sha, inc_thumbs = _parse_file_spec(files.get("artwork"))
    raw_counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
    counts: dict[str, int] = {}
    for k, v in raw_counts.items():
        if isinstance(k, str) and isinstance(v, (int, float)):
            counts[k] = max(0, int(v))

    return SeedManifest(
        format=fmt,
        version=version,
        generated_at=str(data.get("generated_at") or "").strip() or None,
        label=str(data.get("label") or "").strip() or "StreamWeave 种子数据包",
        counts=counts,
        metadata_filename=meta_name,
        metadata_size_bytes=meta_size,
        metadata_sha256=meta_sha,
        artwork_filename=art_name,
        artwork_size_bytes=art_size,
        artwork_sha256=art_sha,
        artwork_includes_episode_thumbs=inc_thumbs,
    )


def seed_downloads_dir(settings: Settings) -> Path:
    directory = Path(settings.logs_path).expanduser().resolve() / "snapshots" / "_seed_downloads"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def compute_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def _poll_transfer_until_done(
    adapter: DirectQuarkAdapter,
    transfer_id: str,
    *,
    timeout_seconds: float = 90.0,
    poll_interval: float = 1.0,
    cancel_event: asyncio.Event | None = None,
) -> str:
    deadline = time.monotonic() + max(10.0, timeout_seconds)
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("用户取消了种子包下载")
        status = await adapter.get_transfer_status(None, transfer_id)
        if status.status == "success" and status.target_file_id:
            return status.target_file_id
        if status.status == "failed":
            raise SeedBundleError(status.error_message or "夸克临时转存失败")
        if time.monotonic() >= deadline:
            raise SeedBundleError("等待夸克临时转存完成超时，请稍后重试")
        await asyncio.sleep(poll_interval)


async def _safe_delete_temp_fid(adapter: DirectQuarkAdapter, file_id: str | None) -> bool:
    """Precisely delete a single newly created temporary seed file in Quark."""
    if not file_id:
        return False
    try:
        await adapter.delete_personal_file(None, file_id)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to delete temporary Quark seed file fid=%s: %s", file_id, exc)
        return False


async def download_quark_seed_file(
    adapter: DirectQuarkAdapter,
    settings: Settings,
    *,
    pwd_id: str,
    stoken: str,
    entry: SeedFileEntry,
    dest_path: Path,
    keep_quark_copy: bool = False,
    check_space: bool = True,
    existing_temp_fid: str | None = None,
    progress_cb: Callable[[int, int, float, int | None], Awaitable[None] | None] | None = None,
    on_temp_fid_created: Callable[[str], Awaitable[None] | None] | None = None,
    on_temp_fid_deleted: Callable[[str], Awaitable[None] | None] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> tuple[Path, str | None]:
    """Transfer one file from a public Quark share to temp folder, stream-download with Range resume, verify, and clean up.

    Returns ``(dest_path, retained_quark_fid)``.  ``retained_quark_fid`` is ``None``
    when ``keep_quark_copy`` is False and the temporary copy was deleted.
    """
    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    # Reuse already-verified complete local archive without re-transferring.
    if dest_path.is_file() and dest_path.stat().st_size > 0:
        if entry.sha256:
            local_sha = await asyncio.to_thread(compute_file_sha256, dest_path)
            if local_sha.lower() == entry.sha256.lower():
                if progress_cb is not None:
                    res = progress_cb(entry.size_bytes, entry.size_bytes, 0.0, 0)
                    if asyncio.iscoroutine(res):
                        await res
                return dest_path, existing_temp_fid
        elif entry.size_bytes > 0 and dest_path.stat().st_size == entry.size_bytes:
            return dest_path, existing_temp_fid

    if check_space and entry.size_bytes > 0:
        check_local_disk_space_for_entry(
            entry=entry,
            dest_path=dest_path,
            media_root=Path(settings.media_library_path) if entry.kind == "artwork" else None,
            include_extract=entry.kind == "artwork",
        )

    if check_space and entry.size_bytes > 0 and not existing_temp_fid:
        try:
            storage = await adapter.get_storage_info(None)
            required = entry.size_bytes + TEMP_QUARK_SPACE_MARGIN_BYTES
            if storage.total_bytes > 0 and storage.free_bytes < required:
                raise InsufficientQuarkSpaceError(required, storage.free_bytes, entry.filename)
        except InsufficientQuarkSpaceError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("Pre-transfer Quark storage check skipped due to error: %s", exc)

    temp_fid = existing_temp_fid
    if not temp_fid:
        transfer = await adapter.transfer_share_entry(
            pwd_id=pwd_id,
            stoken=stoken,
            fid=entry.fid,
            share_fid_token=entry.share_fid_token,
            parent_id=entry.parent_id,
            filename=entry.filename,
            target_folder=settings.seed_bundle_temp_dir,
        )
        temp_fid = await _poll_transfer_until_done(
            adapter,
            transfer.transfer_id,
            timeout_seconds=float(settings.transfer_wait_timeout or 90),
            poll_interval=min(1.5, max(0.3, float(settings.transfer_poll_interval or 1.0))),
            cancel_event=cancel_event,
        )
        if on_temp_fid_created is not None:
            res = on_temp_fid_created(temp_fid)
            if asyncio.iscoroutine(res):
                await res

    part_path = dest_path.with_suffix(dest_path.suffix + ".part")
    expected_size = max(0, int(entry.size_bytes or 0))
    max_attempts = 8
    attempt = 0
    force_refresh = False
    speed_window: deque[tuple[float, int]] = deque()
    last_emit = 0.0

    async def _emit(downloaded: int, total: int, force: bool = False) -> None:
        nonlocal last_emit
        if progress_cb is None:
            return
        now = time.monotonic()
        if not force and (now - last_emit) < 0.35:
            return
        last_emit = now
        speed_window.append((now, downloaded))
        while len(speed_window) > 1 and (now - speed_window[0][0]) > 5.0:
            speed_window.popleft()
        speed = 0.0
        if len(speed_window) >= 2:
            dt = speed_window[-1][0] - speed_window[0][0]
            db = speed_window[-1][1] - speed_window[0][1]
            if dt > 0.05 and db >= 0:
                speed = db / dt
        eta: int | None = None
        if speed > 0 and total > downloaded:
            eta = max(1, int(round((total - downloaded) / speed)))
        elif total > 0 and downloaded >= total:
            eta = 0
        res = progress_cb(downloaded, total, speed, eta)
        if asyncio.iscoroutine(res):
            await res

    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("用户取消了种子包下载")
        attempt += 1
        offset = part_path.stat().st_size if part_path.is_file() else 0
        if expected_size > 0 and offset > expected_size:
            part_path.unlink(missing_ok=True)
            offset = 0
        if expected_size > 0 and offset == expected_size:
            break

        try:
            dl = await adapter.get_download_url(temp_fid, force_refresh=force_refresh)
            force_refresh = False
            headers = dict(dl.headers or {})
            if offset > 0:
                headers["Range"] = f"bytes={offset}-"

            async with httpx.AsyncClient(
                timeout=httpx.Timeout(60.0, connect=15.0, read=60.0),
                follow_redirects=True,
                transport=adapter.transport,
            ) as client:
                async with client.stream("GET", dl.url, headers=headers) as response:
                    if response.status_code in {401, 403, 410}:
                        adapter.invalidate_download_session(temp_fid, reset_auth=False)
                        force_refresh = True
                        if attempt >= max_attempts:
                            raise SeedBundleError(
                                f"夸克下载直链鉴权连续失效（HTTP {response.status_code}），请重新扫码登录夸克后重试"
                            )
                        await asyncio.sleep(min(4.0, 0.5 * attempt))
                        continue
                    if response.status_code == 416 and expected_size > 0 and offset >= expected_size:
                        break
                    if response.status_code not in {200, 206}:
                        if attempt >= max_attempts:
                            raise SeedBundleError(
                                f"夸克文件下载失败（HTTP {response.status_code}）"
                            )
                        await asyncio.sleep(min(5.0, 0.8 * attempt))
                        continue

                    if response.status_code == 200:
                        file_mode = "wb"
                        offset = 0
                        content_len = response.headers.get("content-length")
                        if expected_size <= 0 and content_len and content_len.isdigit():
                            expected_size = int(content_len)
                    else:
                        file_mode = "ab"
                        content_range = response.headers.get("content-range", "")
                        if expected_size <= 0 and "/" in content_range:
                            tail = content_range.rsplit("/", 1)[-1].strip()
                            if tail.isdigit():
                                expected_size = int(tail)

                    downloaded = offset
                    await _emit(downloaded, expected_size, force=True)

                    with part_path.open(file_mode) as out_fh:
                        async for chunk in response.aiter_bytes(chunk_size=256 * 1024):
                            if cancel_event is not None and cancel_event.is_set():
                                raise asyncio.CancelledError("用户取消了种子包下载")
                            if not chunk:
                                continue
                            await asyncio.to_thread(out_fh.write, chunk)
                            downloaded += len(chunk)
                            await _emit(downloaded, expected_size)

            final_part_size = part_path.stat().st_size if part_path.is_file() else 0
            if expected_size <= 0 or final_part_size >= expected_size:
                await _emit(final_part_size, expected_size or final_part_size, force=True)
                break
            # Server ended stream early — seamlessly resume from current byte offset.
            if attempt >= max_attempts:
                raise SeedBundleError(
                    f"下载中断未完成（已接收 {final_part_size}/{expected_size} 字节），稍后可断点续传"
                )
            await asyncio.sleep(min(4.0, 0.5 * attempt))
        except asyncio.CancelledError:
            raise
        except SeedBundleError:
            raise
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError, OSError) as exc:
            if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                raise InsufficientLocalSpaceError(
                    max(expected_size, 1),
                    get_local_free_bytes(dest_path.parent) or 0,
                    entry.filename,
                    stage_label="下载",
                    target_path=dest_path.parent,
                ) from exc
            if attempt >= max_attempts:
                raise SeedBundleError(f"下载网络中断（{type(exc).__name__}），稍后可断点续传") from exc
            await asyncio.sleep(min(6.0, 0.8 * attempt))

    if not part_path.is_file() or part_path.stat().st_size == 0:
        raise SeedBundleError(f"下载文件为空：{entry.filename}")
    if expected_size > 0 and part_path.stat().st_size != expected_size:
        actual = part_path.stat().st_size
        part_path.unlink(missing_ok=True)
        raise SeedBundleError(
            f"下载文件体积与清单不一致（实际 {actual} 字节，预期 {expected_size} 字节），已清理损坏分片"
        )
    if entry.sha256:
        actual_sha = await asyncio.to_thread(compute_file_sha256, part_path)
        if actual_sha.lower() != entry.sha256.lower():
            part_path.unlink(missing_ok=True)
            raise SeedBundleError(
                f"文件 {entry.filename} SHA-256 校验失败，已拒绝并删除损坏文件"
            )

    part_path.replace(dest_path)

    retained_fid: str | None = temp_fid
    if not keep_quark_copy and temp_fid:
        deleted = await _safe_delete_temp_fid(adapter, temp_fid)
        if deleted:
            retained_fid = None
            if on_temp_fid_deleted is not None:
                res = on_temp_fid_deleted(temp_fid)
                if asyncio.iscoroutine(res):
                    await res

    return dest_path, retained_fid


class _DirectoryLinkParser(HTMLParser):
    """Minimal HTML anchor href extractor for standard HTTP directory indexes."""

    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        for k, v in attrs:
            if k.lower() == "href" and v:
                self.hrefs.append(v.strip())


def _extract_direct_children_from_html(html_text: str) -> tuple[list[str], list[str]]:
    """Extract safe direct child folder names and filenames from an HTML directory listing."""
    parser = _DirectoryLinkParser()
    parser.feed(html_text[:MAX_DIRECTORY_HTML_BYTES])
    dirs: list[str] = []
    files: list[str] = []
    seen_dirs: set[str] = set()
    seen_files: set[str] = set()
    for raw_href in parser.hrefs:
        if not raw_href or raw_href.startswith(("#", "?", "/")):
            continue
        if "://" in raw_href or raw_href.startswith("mailto:"):
            continue
        cleaned = raw_href.split("?", 1)[0].split("#", 1)[0]
        cleaned = unquote(cleaned)
        if not cleaned or cleaned in {".", "..", "./", "../"} or ".." in cleaned.split("/"):
            continue
        is_dir = cleaned.endswith("/")
        trimmed = cleaned.strip("/")
        # Only direct children (no nested slashes)
        if not trimmed or "/" in trimmed:
            continue
        if is_dir:
            if trimmed not in seen_dirs:
                seen_dirs.add(trimmed)
                dirs.append(trimmed)
        else:
            if _SAFE_ARCHIVE_NAME_RE.fullmatch(trimmed) and trimmed not in seen_files:
                seen_files.add(trimmed)
                files.append(trimmed)
    return dirs, files


def _is_seed_filename(name: str) -> bool:
    low = (name or "").strip().lower()
    return (
        low == SEED_MANIFEST_FILENAME
        or low.endswith(".swsnap.gz")
        or low.endswith(".swart.tar")
        or low.endswith(".swart.tar.gz")
    )


def _extract_file_dir_and_version(row: dict[str, Any]) -> tuple[str, str | None]:
    """Return ``(dir_path, version_label_or_none)`` for a Quark share file row."""
    rel = str(row.get("relative_path") or row.get("file_name") or "").strip().strip("/")
    if "/" not in rel:
        return "", None
    dir_path = rel.rsplit("/", 1)[0]
    leaf_dir = dir_path.rsplit("/", 1)[-1]
    if parse_version_folder_name(leaf_dir) is not None:
        return dir_path, leaf_dir
    return dir_path, None


async def download_http_seed_file(
    *,
    entry: SeedFileEntry,
    dest_path: Path,
    check_local_space: bool = True,
    media_root: Path | None = None,
    progress_cb: Callable[[int, int, float, int | None], Awaitable[None] | None] | None = None,
    cancel_event: asyncio.Event | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Path:
    """Stream-download one seed file from an HTTP/HTTPS URL with Range resume and SHA-256 verification."""
    if not entry.download_url:
        raise SeedBundleError(f"文件 {entry.filename} 缺少可用的 HTTP 下载直链")

    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    # Reuse already-verified complete local archive without re-downloading.
    if dest_path.is_file() and dest_path.stat().st_size > 0:
        if entry.sha256:
            local_sha = await asyncio.to_thread(compute_file_sha256, dest_path)
            if local_sha.lower() == entry.sha256.lower():
                if progress_cb is not None:
                    res = progress_cb(entry.size_bytes, entry.size_bytes, 0.0, 0)
                    if asyncio.iscoroutine(res):
                        await res
                return dest_path
        elif entry.size_bytes > 0 and dest_path.stat().st_size == entry.size_bytes:
            if progress_cb is not None:
                res = progress_cb(entry.size_bytes, entry.size_bytes, 0.0, 0)
                if asyncio.iscoroutine(res):
                    await res
            return dest_path

    if check_local_space and entry.size_bytes > 0:
        check_local_disk_space_for_entry(
            entry=entry,
            dest_path=dest_path,
            media_root=media_root if entry.kind == "artwork" else None,
            include_extract=entry.kind == "artwork",
        )

    part_path = dest_path.with_suffix(dest_path.suffix + ".part")
    expected_size = max(0, int(entry.size_bytes or 0))
    max_attempts = 8
    attempt = 0
    speed_window: deque[tuple[float, int]] = deque()
    last_emit = 0.0

    async def _emit(downloaded: int, total: int, force: bool = False) -> None:
        nonlocal last_emit
        if progress_cb is None:
            return
        now = time.monotonic()
        if not force and (now - last_emit) < 0.35:
            return
        last_emit = now
        speed_window.append((now, downloaded))
        while len(speed_window) > 1 and (now - speed_window[0][0]) > 5.0:
            speed_window.popleft()
        speed = 0.0
        if len(speed_window) >= 2:
            dt = speed_window[-1][0] - speed_window[0][0]
            db = speed_window[-1][1] - speed_window[0][1]
            if dt > 0.05 and db >= 0:
                speed = db / dt
        eta: int | None = None
        if speed > 0 and total > downloaded:
            eta = max(1, int(round((total - downloaded) / speed)))
        elif total > 0 and downloaded >= total:
            eta = 0
        res = progress_cb(downloaded, total, speed, eta)
        if asyncio.iscoroutine(res):
            await res

    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("用户取消了种子包下载")
        attempt += 1
        offset = part_path.stat().st_size if part_path.is_file() else 0
        if expected_size > 0 and offset > expected_size:
            part_path.unlink(missing_ok=True)
            offset = 0
        if expected_size > 0 and offset == expected_size:
            break

        try:
            headers: dict[str, str] = {"User-Agent": "StreamWeave-SeedClient/1.0"}
            if offset > 0:
                headers["Range"] = f"bytes={offset}-"

            async with httpx.AsyncClient(
                timeout=httpx.Timeout(60.0, connect=15.0, read=60.0),
                follow_redirects=True,
                transport=transport,
            ) as client:
                async with client.stream("GET", entry.download_url, headers=headers) as response:
                    if response.status_code == 416 and expected_size > 0 and offset >= expected_size:
                        break
                    if response.status_code == 404:
                        raise SeedBundleError(
                            f"直链文件不存在（HTTP 404）：{entry.filename}"
                        )
                    if response.status_code not in {200, 206}:
                        if attempt >= max_attempts:
                            raise SeedBundleError(
                                f"直链下载 {entry.filename} 失败（HTTP {response.status_code}）"
                            )
                        await asyncio.sleep(min(5.0, 0.8 * attempt))
                        continue

                    if response.status_code == 200:
                        file_mode = "wb"
                        offset = 0
                        content_len = response.headers.get("content-length")
                        if expected_size <= 0 and content_len and content_len.isdigit():
                            expected_size = int(content_len)
                    else:
                        file_mode = "ab"
                        content_range = response.headers.get("content-range", "")
                        if expected_size <= 0 and "/" in content_range:
                            tail = content_range.rsplit("/", 1)[-1].strip()
                            if tail.isdigit():
                                expected_size = int(tail)

                    downloaded = offset
                    await _emit(downloaded, expected_size, force=True)

                    with part_path.open(file_mode) as out_fh:
                        async for chunk in response.aiter_bytes(chunk_size=512 * 1024):
                            if cancel_event is not None and cancel_event.is_set():
                                raise asyncio.CancelledError("用户取消了种子包下载")
                            if not chunk:
                                continue
                            await asyncio.to_thread(out_fh.write, chunk)
                            downloaded += len(chunk)
                            await _emit(downloaded, expected_size)

            final_part_size = part_path.stat().st_size if part_path.is_file() else 0
            if expected_size <= 0 or final_part_size >= expected_size:
                await _emit(final_part_size, expected_size or final_part_size, force=True)
                break
            if attempt >= max_attempts:
                raise SeedBundleError(
                    f"直链下载中断未完成（已接收 {final_part_size}/{expected_size} 字节），稍后可断点续传"
                )
            await asyncio.sleep(min(4.0, 0.5 * attempt))
        except asyncio.CancelledError:
            raise
        except SeedBundleError:
            raise
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError, OSError) as exc:
            if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                raise InsufficientLocalSpaceError(
                    max(expected_size, 1),
                    get_local_free_bytes(dest_path.parent) or 0,
                    entry.filename,
                    stage_label="下载",
                    target_path=dest_path.parent,
                ) from exc
            if attempt >= max_attempts:
                raise SeedBundleError(f"直链下载网络中断（{type(exc).__name__}），稍后可断点续传") from exc
            await asyncio.sleep(min(6.0, 0.8 * attempt))

    if not part_path.is_file() or part_path.stat().st_size == 0:
        raise SeedBundleError(f"下载文件为空：{entry.filename}")
    if expected_size > 0 and part_path.stat().st_size != expected_size:
        actual = part_path.stat().st_size
        part_path.unlink(missing_ok=True)
        raise SeedBundleError(
            f"下载文件体积与清单不一致（实际 {actual} 字节，预期 {expected_size} 字节），已清理损坏分片"
        )
    if entry.sha256:
        actual_sha = await asyncio.to_thread(compute_file_sha256, part_path)
        if actual_sha.lower() != entry.sha256.lower():
            part_path.unlink(missing_ok=True)
            raise SeedBundleError(
                f"文件 {entry.filename} SHA-256 校验失败，已拒绝并删除损坏文件"
            )

    part_path.replace(dest_path)
    return dest_path


async def _probe_http_file_size(
    client: httpx.AsyncClient,
    url: str,
) -> tuple[bool, int | None]:
    """Check whether an HTTP file URL is reachable and return ``(exists, size_bytes)``."""
    try:
        resp = await client.head(url)
        if resp.status_code == 200:
            cl = resp.headers.get("content-length")
            return True, int(cl) if cl and cl.isdigit() else None
        if resp.status_code in {405, 501}:
            async with client.stream("GET", url, headers={"Range": "bytes=0-0"}) as r2:
                if r2.status_code == 206:
                    cr = r2.headers.get("content-range", "")
                    if "/" in cr:
                        tail = cr.rsplit("/", 1)[-1].strip()
                        if tail.isdigit():
                            return True, int(tail)
                    return True, None
                if r2.status_code == 200:
                    cl = r2.headers.get("content-length")
                    return True, int(cl) if cl and cl.isdigit() else None
        return False, None
    except httpx.HTTPError:
        return False, None


async def _fetch_http_manifest(
    client: httpx.AsyncClient,
    dir_url: str,
) -> tuple[SeedManifest | None, SeedFileEntry | None, str | None]:
    """Attempt to download and parse ``manifest.json`` inside an HTTP directory."""
    manifest_url = urljoin(dir_url, SEED_MANIFEST_FILENAME)
    try:
        resp = await client.get(manifest_url)
    except httpx.HTTPError as exc:
        raise SeedBundleError(f"无法连接 HTTP 种子源 {dir_url}：{type(exc).__name__}") from exc
    if resp.status_code == 404:
        return None, None, None
    if resp.status_code != 200:
        return None, None, f"读取 {manifest_url} 返回 HTTP {resp.status_code}"
    raw = resp.content
    if len(raw) > MAX_MANIFEST_BYTES:
        return None, None, "manifest.json 体积超出 1 MB 安全上限，已忽略清单校验"
    try:
        manifest_obj = parse_manifest_payload(raw)
    except SeedBundleError as exc:
        return None, None, f"解析 manifest.json 失败：{exc}"
    entry = SeedFileEntry(
        kind="manifest",
        filename=SEED_MANIFEST_FILENAME,
        size_bytes=len(raw),
        download_url=manifest_url,
    )
    return manifest_obj, entry, None


async def _inspect_http_single_dir(
    client: httpx.AsyncClient,
    dir_url: str,
    *,
    version_label: str | None = None,
) -> tuple[SeedManifest | None, SeedFileEntry | None, SeedFileEntry | None, SeedFileEntry | None, list[str]]:
    """Inspect one concrete HTTP seed directory (either root or a version subfolder)."""
    warnings: list[str] = []
    manifest_obj, manifest_entry, warn = await _fetch_http_manifest(client, dir_url)
    if warn:
        warnings.append(warn)
    if manifest_entry is not None:
        manifest_entry.version_label = version_label

    html_files: list[str] = []
    if manifest_obj is None:
        try:
            idx_resp = await client.get(dir_url)
            if idx_resp.status_code == 200:
                _, html_files = _extract_direct_children_from_html(idx_resp.text)
        except httpx.HTTPError:
            pass

    async def _resolve_http_entry(
        kind: Literal["metadata", "artwork"],
        expected_name: str | None,
        expected_size: int | None,
        expected_sha: str | None,
        suffixes: tuple[str, ...],
        includes_thumbs: bool | None = None,
    ) -> SeedFileEntry | None:
        candidate_name = expected_name
        if not candidate_name:
            matches = [fn for fn in html_files if any(fn.lower().endswith(sfx) for sfx in suffixes)]
            if matches:
                matches.sort(reverse=True)
                candidate_name = matches[0]
        if not candidate_name:
            return None
        file_url = urljoin(dir_url, quote(candidate_name))
        exists, probed_size = await _probe_http_file_size(client, file_url)
        if not exists:
            if expected_name:
                warnings.append(f"清单声明的 {candidate_name} 在直链目录中不可访问，已跳过")
            return None
        size_bytes = probed_size if probed_size is not None else int(expected_size or 0)
        if expected_size and probed_size is not None and probed_size != expected_size:
            warnings.append(
                f"{candidate_name} 远端文件体积（{probed_size} 字节）与清单记录（{expected_size} 字节）不一致"
            )
        return SeedFileEntry(
            kind=kind,
            filename=candidate_name,
            size_bytes=size_bytes,
            sha256=expected_sha,
            download_url=file_url,
            version_label=version_label,
            includes_episode_thumbs=includes_thumbs,
        )

    metadata_entry = await _resolve_http_entry(
        "metadata",
        manifest_obj.metadata_filename if manifest_obj else None,
        manifest_obj.metadata_size_bytes if manifest_obj else None,
        manifest_obj.metadata_sha256 if manifest_obj else None,
        (".swsnap.gz",),
    )
    artwork_entry = await _resolve_http_entry(
        "artwork",
        manifest_obj.artwork_filename if manifest_obj else None,
        manifest_obj.artwork_size_bytes if manifest_obj else None,
        manifest_obj.artwork_sha256 if manifest_obj else None,
        (".swart.tar", ".swart.tar.gz"),
        includes_thumbs=manifest_obj.artwork_includes_episode_thumbs if manifest_obj else True,
    )
    return manifest_obj, manifest_entry, metadata_entry, artwork_entry, warnings


async def _discover_http_version_dirs(
    client: httpx.AsyncClient,
    root_url: str,
) -> list[str]:
    """Discover semantic version subfolders (e.g. ``v1.0``, ``1.1``) under an HTTP root URL."""
    candidates: list[str] = []
    # 1) Optional structured versions.json index
    try:
        v_resp = await client.get(urljoin(root_url, SEED_VERSIONS_INDEX_FILENAME))
        if v_resp.status_code == 200 and len(v_resp.content) <= MAX_MANIFEST_BYTES:
            payload = v_resp.json()
            raw_list: list[Any] = []
            if isinstance(payload, list):
                raw_list = payload
            elif isinstance(payload, dict):
                if isinstance(payload.get("versions"), list):
                    raw_list = payload["versions"]
                if isinstance(payload.get("latest"), str):
                    raw_list = [payload["latest"], *raw_list]
            for item in raw_list:
                name = str(item or "").strip().strip("/")
                if parse_version_folder_name(name) is not None and name not in candidates:
                    candidates.append(name)
    except (httpx.HTTPError, ValueError):
        pass

    # 2) Standard HTML directory listing (Python http.server, Nginx autoindex, Caddy browse)
    if not candidates:
        try:
            idx_resp = await client.get(root_url)
            if idx_resp.status_code == 200:
                dirs, _ = _extract_direct_children_from_html(idx_resp.text)
                for d in dirs:
                    if parse_version_folder_name(d) is not None and d not in candidates:
                        candidates.append(d)
        except httpx.HTTPError as exc:
            raise SeedBundleError(f"无法访问 HTTP 种子目录 {root_url}：{type(exc).__name__}") from exc

    candidates.sort(key=_version_sort_key, reverse=True)
    return candidates


async def inspect_http_seed_source(
    settings: Settings,
    *,
    share_url: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> SeedInspection:
    """Inspect an HTTP/HTTPS seed directory (supporting direct files or ``v1.0/`` version subfolders)."""
    clean_url = resolve_seed_share_url(settings, share_url)
    if not clean_url:
        raise SeedBundleError("尚未配置种子数据包链接")
    source_type, clean_url = classify_seed_source_url(clean_url)
    if source_type != "http":
        raise SeedBundleError("请提供有效的 HTTP/HTTPS 直链目录地址")

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(20.0, connect=10.0, read=20.0),
        follow_redirects=True,
        headers={"User-Agent": "StreamWeave-SeedClient/1.0"},
        transport=transport,
    ) as client:
        # 1) Check if clean_url itself directly hosts a manifest.json or seed archives.
        tail_seg = Path(urlsplit(clean_url).path.rstrip("/")).name
        tail_ver = tail_seg if parse_version_folder_name(tail_seg) is not None else None
        manifest_obj, manifest_entry, meta_entry, art_entry, warnings = await _inspect_http_single_dir(
            client,
            clean_url,
            version_label=tail_ver,
        )
        if meta_entry is not None or art_entry is not None:
            if manifest_entry is None:
                warnings.append("直链目录中未找到 manifest.json，将按文件后缀识别数据包（跳过 SHA-256 校验）")
            return SeedInspection(
                share_url=clean_url,
                pwd_id="",
                stoken="",
                manifest=manifest_obj,
                manifest_entry=manifest_entry,
                metadata_entry=meta_entry,
                artwork_entry=art_entry,
                source_type="http",
                selected_version=tail_ver,
                available_versions=[tail_ver] if tail_ver else [],
                warnings=warnings,
            )

        # 2) Otherwise discover versioned subfolders (v1.0/, 1.1/, 1.2/, ...) and pick the latest valid one.
        version_dirs = await _discover_http_version_dirs(client, clean_url)
        if not version_dirs:
            raise SeedBundleError(
                f"HTTP 直链目录 {clean_url} 中未找到 manifest.json、数据包文件或版本子目录（如 v1.0/）"
            )

        valid_versions: list[
            tuple[str, SeedManifest | None, SeedFileEntry | None, SeedFileEntry | None, SeedFileEntry | None, list[str]]
        ] = []
        for ver in version_dirs:
            ver_url = urljoin(clean_url, f"{quote(ver)}/")
            v_manifest, v_m_entry, v_meta, v_art, v_warns = await _inspect_http_single_dir(
                client,
                ver_url,
                version_label=ver,
            )
            if v_meta is not None or v_art is not None:
                valid_versions.append((ver, v_manifest, v_m_entry, v_meta, v_art, v_warns))

        if not valid_versions:
            raise SeedBundleError(
                f"在版本目录（{', '.join(version_dirs)}）中均未找到可识别的目录快照 (.swsnap.gz) 或图片包 (.swart.tar)"
            )

        sel_ver, sel_manifest, sel_m_entry, sel_meta, sel_art, sel_warns = valid_versions[0]
        available_versions = [v[0] for v in valid_versions]
        artwork_version: str | None = None

        # If the latest version only updates metadata, reuse the newest artwork archive from an earlier version.
        if sel_art is None and len(valid_versions) > 1:
            for prev_ver, _, _, _, prev_art, _ in valid_versions[1:]:
                if prev_art is not None:
                    sel_art = prev_art
                    artwork_version = prev_ver
                    sel_warns.append(
                        f"最新版本 {sel_ver} 未单独附带图片包，已自动复用 {prev_ver} 的预缓存图片包"
                    )
                    break

        if sel_m_entry is None:
            sel_warns.append(
                f"版本目录 {sel_ver} 中未找到 manifest.json，将按文件后缀识别数据包（跳过 SHA-256 校验）"
            )

        return SeedInspection(
            share_url=clean_url,
            pwd_id="",
            stoken="",
            manifest=sel_manifest,
            manifest_entry=sel_m_entry,
            metadata_entry=sel_meta,
            artwork_entry=sel_art,
            source_type="http",
            selected_version=sel_ver,
            available_versions=available_versions,
            artwork_version=artwork_version,
            warnings=sel_warns,
        )


async def inspect_quark_seed_share(
    settings: Settings,
    *,
    share_url: str | None = None,
    share_password: str | None = None,
    fetch_manifest: bool = True,
    adapter: DirectQuarkAdapter | None = None,
) -> SeedInspection:
    """Inspect a public Quark seed folder (supporting flat root or ``v1.0/`` version subfolders)."""
    clean_url = resolve_seed_share_url(settings, share_url)
    if not clean_url:
        raise SeedBundleError("尚未配置种子数据包分享链接，请先在设置或界面中填写分享地址")
    password = (
        share_password
        if share_password is not None
        else (settings.seed_bundle_share_password or "")
    ).strip()

    owned_adapter = False
    use_auth = bool(settings.quark_cookie and settings.quark_adapter_mode == "direct")
    if adapter is None:
        adapter = DirectQuarkAdapter(settings, authenticated=use_auth)
        owned_adapter = True

    warnings: list[str] = []
    try:
        source = Source(share_url=clean_url, share_password=password or None)
        pwd_id, stoken, files = await adapter.list_share_files(source, max_files=300, max_depth=3)
        if not files:
            raise SeedBundleError("该夸克分享文件夹为空，未找到任何种子数据包文件")

        # Group files by their parent directory and detect semantic version subfolders (v1.0, 1.1, ...).
        dir_groups: dict[str, list[dict[str, Any]]] = {}
        dir_versions: dict[str, str | None] = {}
        for row in files:
            name = str(row.get("file_name") or "").strip()
            if not name:
                continue
            dir_path, ver_label = _extract_file_dir_and_version(row)
            dir_groups.setdefault(dir_path, []).append(row)
            dir_versions[dir_path] = ver_label

        version_dir_candidates: list[tuple[str, str, list[dict[str, Any]]]] = []
        for dir_path, group_rows in dir_groups.items():
            ver_label = dir_versions.get(dir_path)
            if ver_label is None:
                continue
            if any(_is_seed_filename(str(r.get("file_name") or "")) for r in group_rows):
                version_dir_candidates.append((dir_path, ver_label, group_rows))

        selected_version: str | None = None
        available_versions: list[str] = []
        artwork_version: str | None = None
        fallback_artwork_candidates: list[tuple[str, list[dict[str, Any]]]] = []

        if version_dir_candidates:
            version_dir_candidates.sort(
                key=lambda item: (
                    _version_sort_key(item[1]),
                    max(int(r.get("updated_at") or 0) for r in item[2]),
                ),
                reverse=True,
            )
            _, selected_version, active_files = version_dir_candidates[0]
            available_versions = [item[1] for item in version_dir_candidates]
            fallback_artwork_candidates = [
                (item[1], item[2]) for item in version_dir_candidates[1:]
            ]
        else:
            active_files = files

        async def _load_manifest_for_rows(
            group_rows: list[dict[str, Any]],
            *,
            tag_suffix: str,
            ver_label: str | None,
            record_warnings: bool,
        ) -> tuple[SeedManifest | None, SeedFileEntry | None]:
            manifest_raw = next(
                (r for r in group_rows if str(r.get("file_name") or "").strip() == SEED_MANIFEST_FILENAME),
                None,
            )
            if manifest_raw is None:
                if record_warnings:
                    warnings.append("分享目录中未找到 manifest.json，将按文件后缀识别数据包（跳过 SHA-256 校验）")
                return None, None
            m_entry = SeedFileEntry(
                kind="manifest",
                filename=SEED_MANIFEST_FILENAME,
                size_bytes=int(manifest_raw.get("size") or 0),
                fid=str(manifest_raw.get("fid") or ""),
                parent_id=str(manifest_raw.get("parent_id") or "0"),
                share_fid_token=str(manifest_raw.get("share_fid_token") or ""),
                version_label=ver_label,
            )
            if not (fetch_manifest and adapter.authenticated):
                return None, m_entry
            if m_entry.size_bytes > MAX_MANIFEST_BYTES:
                if record_warnings:
                    warnings.append("manifest.json 体积超出安全上限，已忽略清单校验")
                return None, m_entry
            dl_dir = seed_downloads_dir(settings)
            safe_suffix = re.sub(r"[^A-Za-z0-9._-]", "_", tag_suffix)
            manifest_dest = dl_dir / f"_manifest_{pwd_id}_{safe_suffix}.json"
            manifest_dest.unlink(missing_ok=True)
            try:
                await download_quark_seed_file(
                    adapter,
                    settings,
                    pwd_id=pwd_id,
                    stoken=stoken,
                    entry=m_entry,
                    dest_path=manifest_dest,
                    keep_quark_copy=False,
                    check_space=False,
                )
                raw_bytes = await asyncio.to_thread(manifest_dest.read_bytes)
                return parse_manifest_payload(raw_bytes), m_entry
            except Exception as exc:  # noqa: BLE001
                if record_warnings:
                    warnings.append(f"读取 manifest.json 失败，已降级为目录识别：{exc}")
                return None, m_entry
            finally:
                manifest_dest.unlink(missing_ok=True)

        manifest_obj, manifest_entry = await _load_manifest_for_rows(
            active_files,
            tag_suffix=selected_version or "root",
            ver_label=selected_version,
            record_warnings=True,
        )

        def _pick_entry(
            group_rows: list[dict[str, Any]],
            kind: Literal["metadata", "artwork"],
            expected_name: str | None,
            expected_sha: str | None,
            suffixes: tuple[str, ...],
            *,
            ver_label: str | None = None,
            includes_thumbs: bool | None = None,
        ) -> SeedFileEntry | None:
            by_name: dict[str, dict[str, Any]] = {}
            for row in group_rows:
                nm = str(row.get("file_name") or "").strip()
                if nm and nm not in by_name:
                    by_name[nm] = row
            chosen: dict[str, Any] | None = None
            if expected_name and expected_name in by_name:
                chosen = by_name[expected_name]
            else:
                candidates = [
                    row
                    for row in group_rows
                    if any(str(row.get("file_name") or "").lower().endswith(sfx) for sfx in suffixes)
                ]
                if candidates:
                    candidates.sort(
                        key=lambda r: (int(r.get("updated_at") or 0), int(r.get("size") or 0)),
                        reverse=True,
                    )
                    chosen = candidates[0]
            if chosen is None:
                return None
            return SeedFileEntry(
                kind=kind,
                filename=str(chosen["file_name"]),
                size_bytes=int(chosen.get("size") or 0),
                sha256=expected_sha,
                fid=str(chosen.get("fid") or ""),
                parent_id=str(chosen.get("parent_id") or "0"),
                share_fid_token=str(chosen.get("share_fid_token") or ""),
                version_label=ver_label,
                includes_episode_thumbs=includes_thumbs,
            )

        metadata_entry = _pick_entry(
            active_files,
            "metadata",
            manifest_obj.metadata_filename if manifest_obj else None,
            manifest_obj.metadata_sha256 if manifest_obj else None,
            (".swsnap.gz",),
            ver_label=selected_version,
        )
        artwork_entry = _pick_entry(
            active_files,
            "artwork",
            manifest_obj.artwork_filename if manifest_obj else None,
            manifest_obj.artwork_sha256 if manifest_obj else None,
            (".swart.tar", ".swart.tar.gz"),
            ver_label=selected_version,
            includes_thumbs=(
                manifest_obj.artwork_includes_episode_thumbs if manifest_obj else True
            ),
        )

        # If the latest version subfolder only contains metadata, reuse artwork from the newest earlier version.
        if artwork_entry is None and fallback_artwork_candidates:
            for prev_ver, prev_rows in fallback_artwork_candidates:
                has_art = any(
                    str(r.get("file_name") or "").lower().endswith((".swart.tar", ".swart.tar.gz"))
                    for r in prev_rows
                )
                if not has_art:
                    continue
                prev_manifest, _ = await _load_manifest_for_rows(
                    prev_rows,
                    tag_suffix=f"art_{prev_ver}",
                    ver_label=prev_ver,
                    record_warnings=False,
                )
                artwork_entry = _pick_entry(
                    prev_rows,
                    "artwork",
                    prev_manifest.artwork_filename if prev_manifest else None,
                    prev_manifest.artwork_sha256 if prev_manifest else None,
                    (".swart.tar", ".swart.tar.gz"),
                    ver_label=prev_ver,
                    includes_thumbs=(
                        prev_manifest.artwork_includes_episode_thumbs if prev_manifest else True
                    ),
                )
                if artwork_entry is not None:
                    artwork_version = prev_ver
                    warnings.append(
                        f"最新版本 {selected_version} 未单独附带图片包，已自动复用 {prev_ver} 的预缓存图片包"
                    )
                    break

        if metadata_entry is None and artwork_entry is None:
            raise SeedBundleError("分享文件夹中未找到可识别的目录快照 (.swsnap.gz) 或图片包 (.swart.tar)")

        return SeedInspection(
            share_url=clean_url,
            pwd_id=pwd_id,
            stoken=stoken,
            manifest=manifest_obj,
            manifest_entry=manifest_entry,
            metadata_entry=metadata_entry,
            artwork_entry=artwork_entry,
            source_type="quark",
            selected_version=selected_version,
            available_versions=available_versions,
            artwork_version=artwork_version,
            warnings=warnings,
        )
    finally:
        if owned_adapter:
            await adapter.aclose()


async def inspect_seed_source(
    settings: Settings,
    *,
    share_url: str | None = None,
    share_password: str | None = None,
    fetch_manifest: bool = True,
    adapter: DirectQuarkAdapter | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> SeedInspection:
    """Inspect either a public Quark share folder or an HTTP/HTTPS direct seed directory."""
    clean_url = resolve_seed_share_url(settings, share_url)
    if not clean_url:
        raise SeedBundleError("尚未配置种子数据包链接，请先在设置或界面中填写夸克分享链接或 HTTP 直链目录")
    source_type, canonical = classify_seed_source_url(clean_url)
    if source_type == "http":
        return await inspect_http_seed_source(
            settings,
            share_url=canonical,
            transport=http_transport,
        )
    return await inspect_quark_seed_share(
        settings,
        share_url=canonical,
        share_password=share_password,
        fetch_manifest=fetch_manifest,
        adapter=adapter,
    )


def _parse_item_meta(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


async def extract_artwork_archive(
    session: AsyncSession,
    settings: Settings,
    archive_path: Path,
    *,
    progress_cb: Callable[[int, int], Awaitable[None] | None] | None = None,
    detail_cb: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> ArtworkExtractSummary:
    """Safely extract verified artwork from a ``.swart.tar`` archive into local STRM folders."""
    archive_path = Path(archive_path)
    if not archive_path.is_file():
        raise SeedBundleError(f"图片归档文件不存在：{archive_path}")

    archive_size = archive_path.stat().st_size
    media_root_check = Path(settings.media_library_path).expanduser().resolve()
    expected_extract = estimate_artwork_extracted_bytes(archive_path.name, archive_size)
    media_free = get_local_free_bytes(media_root_check)
    if (
        expected_extract > 0
        and media_free is not None
        and media_free < expected_extract + LOCAL_ARTWORK_SPACE_MARGIN_BYTES
    ):
        raise InsufficientLocalSpaceError(
            expected_extract + LOCAL_ARTWORK_SPACE_MARGIN_BYTES,
            media_free,
            archive_path.name,
            stage_label="解压图片包",
            target_path=media_root_check,
        )

    items = list(
        (
            await session.execute(
                select(MediaItem)
                .where(
                    MediaItem.status == ItemStatus.active,
                    MediaItem.demo_data.is_(False),
                    MediaItem.tmdb_id.is_not(None),
                )
                .options(selectinload(MediaItem.episodes))
            )
        ).scalars().all()
    )

    hot_source = "douban_hot" if settings.trending_source == "douban" else "tmdb_trending"
    hot_or_variety_ids: set[str] = set()
    targets = (
        await session.execute(
            select(CatalogTarget.matched_media_item_id, CatalogTarget.source, CatalogTarget.collection_ranks).where(
                CatalogTarget.status == CatalogTargetStatus.matched,
                CatalogTarget.matched_media_item_id.is_not(None),
            )
        )
    ).all()
    for mid, src, ranks in targets:
        if not mid:
            continue
        if src in {hot_source, DOUBAN_VARIETY_COLLECTION} or (
            ranks and f'"{DOUBAN_VARIETY_COLLECTION}":' in ranks
        ):
            hot_or_variety_ids.add(str(mid))

    item_map: dict[tuple[str, str], MediaItem] = {}
    for it in items:
        if it.tmdb_id:
            item_map[(it.media_type.value, str(it.tmdb_id))] = it

    generator = CatalogGenerator(session, settings)
    media_root = Path(settings.media_library_path).expanduser().resolve()
    summary = ArtworkExtractSummary()

    # Pre-count total regular files for progress reporting.
    def _count_members() -> int:
        with tarfile.open(archive_path, "r:*") as tf:
            return sum(1 for m in tf.getmembers() if m.isfile())

    total_members = await asyncio.to_thread(_count_members)

    item_folder_cache: dict[str, Path] = {}
    item_episode_slots: dict[str, set[tuple[int, int]]] = {}
    for it in items:
        item_episode_slots[it.id] = {
            (int(ep.season_number), int(ep.episode_number)) for ep in it.episodes
        }

    touched_artwork_items: set[str] = set()
    touched_episode_thumbs: dict[str, set[str]] = {}
    processed = 0
    last_emit = 0.0
    last_target_dir = ""
    last_target_file = ""

    def _get_item_folder(item: MediaItem) -> Path:
        cached = item_folder_cache.get(item.id)
        if cached is None:
            cached = generator._artwork_folder(item)
            item_folder_cache[item.id] = cached
        return cached

    def _extract_sync_batch() -> None:
        # Stream tar sequentially in a worker thread? We iterate in chunks to allow cancellation and async progress updates.
        pass

    del _extract_sync_batch

    with tarfile.open(archive_path, "r:*") as tf:
        for member in tf:
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError("用户取消了图片包解压")
            if member.isdir():
                continue
            processed += 1

            # Strict security validation: regular files only, no path traversal, no symlinks/hardlinks.
            if not member.isfile():
                summary.rejected_unsafe += 1
                continue
            raw_name = member.name.lstrip("./")
            if (
                not raw_name
                or member.name.startswith("/")
                or ".." in Path(raw_name).parts
                or member.size <= 0
                or member.size > MAX_ARTWORK_IMAGE_BYTES
            ):
                summary.rejected_unsafe += 1
                continue

            item_match = _ITEM_ARTWORK_MEMBER_RE.fullmatch(raw_name)
            thumb_match = None if item_match else _EPISODE_THUMB_MEMBER_RE.fullmatch(raw_name)
            if not item_match and not thumb_match:
                summary.rejected_unsafe += 1
                continue

            if item_match:
                mtype_str, tmdb_id, stem, _ext = item_match.groups()
                item = item_map.get((mtype_str.lower(), tmdb_id))
                if item is None:
                    summary.skipped_unmatched += 1
                    continue
                canonical_stem = "fanart" if stem.lower() == "backdrop" else stem.lower()
                folder = _get_item_folder(item)
                extracted_fh = tf.extractfile(member)
                if extracted_fh is None:
                    summary.rejected_unsafe += 1
                    continue
                payload = await asyncio.to_thread(extracted_fh.read, MAX_ARTWORK_IMAGE_BYTES + 1)
                if not payload or len(payload) > MAX_ARTWORK_IMAGE_BYTES:
                    summary.rejected_unsafe += 1
                    continue
                magic_ext = detect_image_extension(payload[:16])
                if not magic_ext:
                    summary.rejected_unsafe += 1
                    continue
                # CatalogGenerator checks poster.jpg / fanart.jpg for JPEG images; keep exact ext for png/webp.
                dest_name = f"{canonical_stem}{magic_ext}"
                dest_file = ensure_within(media_root, (folder / dest_name).relative_to(media_root))
                last_target_dir = str(folder.relative_to(media_root)).removeprefix("STRM/")
                last_target_file = dest_name
                if dest_file.is_file() and dest_file.stat().st_size > 0:
                    summary.skipped_existing += 1
                else:
                    await asyncio.to_thread(atomic_write_bytes, dest_file, payload)
                    summary.extracted += 1
                if canonical_stem in {"poster", "fanart"}:
                    touched_artwork_items.add(item.id)
            elif thumb_match:
                mtype_str, tmdb_id, s_str, e_str, _ext = thumb_match.groups()
                item = item_map.get((mtype_str.lower(), tmdb_id))
                if item is None:
                    summary.skipped_unmatched += 1
                    continue
                season_num = int(s_str)
                ep_num = int(e_str)
                folder = _get_item_folder(item)
                extracted_fh = tf.extractfile(member)
                if extracted_fh is None:
                    summary.rejected_unsafe += 1
                    continue
                payload = await asyncio.to_thread(extracted_fh.read, MAX_ARTWORK_IMAGE_BYTES + 1)
                if not payload or len(payload) > MAX_ARTWORK_IMAGE_BYTES:
                    summary.rejected_unsafe += 1
                    continue
                magic_ext = detect_image_extension(payload[:16])
                if not magic_ext:
                    summary.rejected_unsafe += 1
                    continue
                base = episode_basename(item.title, season_num, ep_num, item.year)
                # CatalogGenerator._write_episode_metadata always checks ``{base}-thumb.jpg``.
                dest_file = ensure_within(
                    media_root,
                    (folder / season_folder(season_num) / f"{base}-thumb.jpg").relative_to(
                        media_root
                    ),
                )
                last_target_dir = str((folder / season_folder(season_num)).relative_to(media_root)).removeprefix("STRM/")
                last_target_file = f"{base}-thumb.jpg"
                if dest_file.is_file() and dest_file.stat().st_size > 0:
                    summary.skipped_existing += 1
                else:
                    await asyncio.to_thread(atomic_write_bytes, dest_file, payload)
                    summary.extracted += 1
                    summary.episode_thumbs_extracted += 1
                touched_episode_thumbs.setdefault(item.id, set()).add(f"{season_num}:{ep_num}")

            now = time.monotonic()
            if (progress_cb is not None or detail_cb is not None) and (
                processed % 25 == 0 or (now - last_emit) >= 0.4
            ):
                last_emit = now
                if progress_cb is not None:
                    res = progress_cb(processed, total_members)
                    if asyncio.iscoroutine(res):
                        await res
                if detail_cb is not None:
                    dres = detail_cb(
                        {
                            "processed": processed,
                            "total": total_members,
                            "extracted": summary.extracted,
                            "skipped_existing": summary.skipped_existing,
                            "skipped_unmatched": summary.skipped_unmatched,
                            "episode_thumbs_extracted": summary.episode_thumbs_extracted,
                            "current_dir": last_target_dir,
                            "current_file": last_target_file,
                        }
                    )
                    if asyncio.iscoroutine(dres):
                        await dres

    if progress_cb is not None:
        res = progress_cb(total_members, total_members)
        if asyncio.iscoroutine(res):
            await res
    if detail_cb is not None:
        dres = detail_cb(
            {
                "processed": total_members,
                "total": total_members,
                "extracted": summary.extracted,
                "skipped_existing": summary.skipped_existing,
                "skipped_unmatched": summary.skipped_unmatched,
                "episode_thumbs_extracted": summary.episode_thumbs_extracted,
                "current_dir": last_target_dir,
                "current_file": last_target_file,
            }
        )
        if asyncio.iscoroutine(dres):
            await dres

    # Mark artwork cache flags on matched MediaItems so CatalogGenerator skips remote TMDB image fetches.
    item_by_id = {it.id: it for it in items}
    for item_id in touched_artwork_items | set(touched_episode_thumbs):
        item = item_by_id.get(item_id)
        if item is None:
            continue
        meta = _parse_item_meta(item.extra_meta)
        changed = False
        if item_id in touched_artwork_items:
            folder = _get_item_folder(item)
            has_poster = any((folder / f"poster{ext}").is_file() for ext in (".jpg", ".png", ".webp"))
            has_fanart = any((folder / f"fanart{ext}").is_file() for ext in (".jpg", ".png", ".webp"))
            needs_poster = bool((item.poster_path or "").strip())
            needs_fanart = bool((item.backdrop_path or "").strip())
            if (not needs_poster or has_poster) and (not needs_fanart or has_fanart):
                if meta.get("artwork_cached") is not True:
                    meta["artwork_cached"] = True
                    changed = True
        if item_id in touched_episode_thumbs:
            existing_cached = set(
                str(x) for x in (meta.get("episode_metadata_cached") or []) if isinstance(x, str)
            )
            merged_cached = sorted(
                existing_cached | touched_episode_thumbs[item_id],
                key=lambda val: tuple(int(p) for p in val.split(":", 1)) if ":" in val else (0, 0),
            )
            target_size = "original" if item_id in hot_or_variety_ids else "w780"
            if meta.get("episode_metadata_cached") != merged_cached:
                meta["episode_metadata_cached"] = merged_cached
                changed = True
            if meta.get("episode_image_size") != target_size:
                meta["episode_image_size"] = target_size
                changed = True
        if changed:
            item.extra_meta = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
            summary.updated_items += 1

    await session.flush()
    return summary
