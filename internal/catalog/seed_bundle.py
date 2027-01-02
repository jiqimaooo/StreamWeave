"""Quark-hosted sanitized seed bundle inspection, resumable download, and artwork extraction.

A seed bundle lives inside a fixed public Quark share folder containing up to
three files:

1. ``manifest.json`` — version metadata, item counts, byte sizes, and SHA-256 digests.
2. ``streamweave-catalog.swsnap.gz`` — sanitized catalog snapshot (NDJSON+gzip).
3. ``streamweave-artwork.swart.tar`` — uncompressed tar archive of verified poster,
   fanart, season poster, and episode still images keyed by ``v1/<media_type>/<tmdb_id>/...``.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import tarfile
import time
from typing import Any, Awaitable, Callable, Literal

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
MAX_MANIFEST_BYTES = 1 * 1024 * 1024  # 1 MiB
MAX_ARTWORK_IMAGE_BYTES = 8 * 1024 * 1024  # 8 MiB per image
TEMP_QUARK_SPACE_MARGIN_BYTES = 200 * 1024 * 1024  # 200 MiB headroom

# Conservative speed estimates for UX guidance only (bytes/sec).
VIP_ESTIMATED_SPEED_BPS = 15 * 1024 * 1024  # ~15 MB/s
NON_VIP_ESTIMATED_SPEED_BPS = 200 * 1024  # ~200 KB/s

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$", re.I)
_SAFE_ARCHIVE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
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
    includes_episode_thumbs: bool | None = None

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "size_mb": round(self.size_bytes / (1024 * 1024), 2),
            "sha256_prefix": self.sha256[:16] if self.sha256 else None,
            "available": bool(self.fid and self.share_fid_token),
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
    warnings: list[str] = field(default_factory=list)

    def to_public_dict(self, *, free_bytes: int | None = None) -> dict[str, Any]:
        meta_bytes = self.metadata_entry.size_bytes if self.metadata_entry else 0
        art_bytes = self.artwork_entry.size_bytes if self.artwork_entry else 0
        total_bytes = meta_bytes + art_bytes
        max_single_bytes = max(meta_bytes, art_bytes)

        def _eta(size: int, speed: int) -> int:
            if size <= 0 or speed <= 0:
                return 0
            return max(1, int(round(size / speed)))

        enough_for_meta = (
            None
            if free_bytes is None or meta_bytes <= 0
            else free_bytes >= meta_bytes + TEMP_QUARK_SPACE_MARGIN_BYTES
        )
        enough_for_full = (
            None
            if free_bytes is None or max_single_bytes <= 0
            else free_bytes >= max_single_bytes + TEMP_QUARK_SPACE_MARGIN_BYTES
        )

        return {
            "share_url": self.share_url,
            "manifest": self.manifest.to_dict() if self.manifest else None,
            "metadata": self.metadata_entry.to_public_dict() if self.metadata_entry else None,
            "artwork": self.artwork_entry.to_public_dict() if self.artwork_entry else None,
            "total_bytes": total_bytes,
            "total_mb": round(total_bytes / (1024 * 1024), 2),
            "required_temp_quark_bytes": (
                max_single_bytes + TEMP_QUARK_SPACE_MARGIN_BYTES if max_single_bytes > 0 else 0
            ),
            "enough_space_for_metadata": enough_for_meta,
            "enough_space_for_full": enough_for_full,
            "estimates": {
                "metadata_vip_seconds": _eta(meta_bytes, VIP_ESTIMATED_SPEED_BPS),
                "metadata_non_vip_seconds": _eta(meta_bytes, NON_VIP_ESTIMATED_SPEED_BPS),
                "full_vip_seconds": _eta(total_bytes, VIP_ESTIMATED_SPEED_BPS),
                "full_non_vip_seconds": _eta(total_bytes, NON_VIP_ESTIMATED_SPEED_BPS),
                "artwork_vip_seconds": _eta(art_bytes, VIP_ESTIMATED_SPEED_BPS),
                "artwork_non_vip_seconds": _eta(art_bytes, NON_VIP_ESTIMATED_SPEED_BPS),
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


def resolve_seed_share_url(settings: Settings, override_url: str | None = None) -> str:
    """Return effective canonical Quark seed share URL or empty string if unconfigured."""
    raw = (
        (override_url or "").strip()
        or (settings.seed_bundle_share_url or "").strip()
        or DEFAULT_SEED_BUNDLE_SHARE_URL.strip()
    )
    if not raw:
        return ""
    clean, _ = sanitize_public_share_url(raw)
    if not clean:
        raise SeedBundleError("无效的夸克分享链接，请填写形如 https://pan.quark.cn/s/xxxx 的公开分享地址")
    return clean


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


async def inspect_quark_seed_share(
    settings: Settings,
    *,
    share_url: str | None = None,
    share_password: str | None = None,
    fetch_manifest: bool = True,
    adapter: DirectQuarkAdapter | None = None,
) -> SeedInspection:
    """Inspect a public Quark seed folder and optionally read its ``manifest.json``."""
    clean_url = resolve_seed_share_url(settings, share_url)
    if not clean_url:
        raise SeedBundleError("尚未配置种子数据包夸克分享链接，请先在设置或界面中填写分享地址")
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
        pwd_id, stoken, files = await adapter.list_share_files(source, max_files=200, max_depth=2)
        if not files:
            raise SeedBundleError("该夸克分享文件夹为空，未找到任何种子数据包文件")

        by_name: dict[str, dict[str, Any]] = {}
        for row in files:
            name = str(row.get("file_name") or "").strip()
            if name and name not in by_name:
                by_name[name] = row

        manifest_raw = by_name.get(SEED_MANIFEST_FILENAME)
        manifest_entry: SeedFileEntry | None = None
        if manifest_raw is not None:
            manifest_entry = SeedFileEntry(
                kind="manifest",
                filename=SEED_MANIFEST_FILENAME,
                size_bytes=int(manifest_raw.get("size") or 0),
                fid=str(manifest_raw.get("fid") or ""),
                parent_id=str(manifest_raw.get("parent_id") or "0"),
                share_fid_token=str(manifest_raw.get("share_fid_token") or ""),
            )

        manifest_obj: SeedManifest | None = None
        if fetch_manifest and manifest_entry is not None and adapter.authenticated:
            if manifest_entry.size_bytes > MAX_MANIFEST_BYTES:
                warnings.append("manifest.json 体积超出安全上限，已忽略清单校验")
            else:
                dl_dir = seed_downloads_dir(settings)
                manifest_dest = dl_dir / f"_manifest_{pwd_id}.json"
                manifest_dest.unlink(missing_ok=True)
                try:
                    await download_quark_seed_file(
                        adapter,
                        settings,
                        pwd_id=pwd_id,
                        stoken=stoken,
                        entry=manifest_entry,
                        dest_path=manifest_dest,
                        keep_quark_copy=False,
                        check_space=False,
                    )
                    raw_bytes = await asyncio.to_thread(manifest_dest.read_bytes)
                    manifest_obj = parse_manifest_payload(raw_bytes)
                except Exception as exc:  # noqa: BLE001
                    warnings.append(f"读取 manifest.json 失败，已降级为目录识别：{exc}")
                finally:
                    manifest_dest.unlink(missing_ok=True)
        elif manifest_entry is None:
            warnings.append("分享目录中未找到 manifest.json，将按文件后缀识别数据包（跳过 SHA-256 校验）")

        def _pick_entry(
            kind: Literal["metadata", "artwork"],
            expected_name: str | None,
            expected_sha: str | None,
            suffixes: tuple[str, ...],
            includes_thumbs: bool | None = None,
        ) -> SeedFileEntry | None:
            chosen: dict[str, Any] | None = None
            if expected_name and expected_name in by_name:
                chosen = by_name[expected_name]
            else:
                candidates = [
                    row
                    for row in files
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
                includes_episode_thumbs=includes_thumbs,
            )

        metadata_entry = _pick_entry(
            "metadata",
            manifest_obj.metadata_filename if manifest_obj else None,
            manifest_obj.metadata_sha256 if manifest_obj else None,
            (".swsnap.gz",),
        )
        artwork_entry = _pick_entry(
            "artwork",
            manifest_obj.artwork_filename if manifest_obj else None,
            manifest_obj.artwork_sha256 if manifest_obj else None,
            (".swart.tar", ".swart.tar.gz"),
            includes_thumbs=(
                manifest_obj.artwork_includes_episode_thumbs if manifest_obj else True
            ),
        )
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
            warnings=warnings,
        )
    finally:
        if owned_adapter:
            await adapter.aclose()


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
    cancel_event: asyncio.Event | None = None,
) -> ArtworkExtractSummary:
    """Safely extract verified artwork from a ``.swart.tar`` archive into local STRM folders."""
    archive_path = Path(archive_path)
    if not archive_path.is_file():
        raise SeedBundleError(f"图片归档文件不存在：{archive_path}")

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
                if dest_file.is_file() and dest_file.stat().st_size > 0:
                    summary.skipped_existing += 1
                else:
                    await asyncio.to_thread(atomic_write_bytes, dest_file, payload)
                    summary.extracted += 1
                    summary.episode_thumbs_extracted += 1
                touched_episode_thumbs.setdefault(item.id, set()).add(f"{season_num}:{ep_num}")

            now = time.monotonic()
            if progress_cb is not None and (processed % 25 == 0 or (now - last_emit) >= 0.4):
                last_emit = now
                res = progress_cb(processed, total_members)
                if asyncio.iscoroutine(res):
                    await res

    if progress_cb is not None:
        res = progress_cb(total_members, total_members)
        if asyncio.iscoroutine(res):
            await res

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
