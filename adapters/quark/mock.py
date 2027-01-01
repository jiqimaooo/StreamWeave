"""Mock Quark adapter for end-to-end MVP without real credentials."""

from __future__ import annotations

import asyncio
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from adapters.quark.base import (
    AccountInfo,
    MediaValidation,
    PersonalFile,
    PlaybackURL,
    QuarkTransferAdapter,
    ShareFile,
    Source,
    StorageInfo,
    TransferResult,
    TransferStatus,
)
from internal.common.logging import get_logger
from internal.common.paths import ensure_within
from internal.config.settings import Settings, get_settings
from internal.media_validation import validate_video_header
from internal.security.auth import create_mock_stream_signature

logger = get_logger(__name__)
_SAFE_MOCK_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class MockQuarkAdapter(QuarkTransferAdapter):
    """Simulates transfer by copying a small generated test video into mock cache."""

    def __init__(self, settings: Settings | None = None, public_api_base: str | None = None):
        self.settings = settings or get_settings()
        self.cache_root = Path(self.settings.mock_quark_cache_path)
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self._transfers: dict[str, TransferStatus] = {}
        self._files: dict[str, PersonalFile] = {}
        self._index_path = self.cache_root / ".index.json"
        self._load_index()
        self.public_api_base = (
            public_api_base or self.settings.public_api_base
        ).rstrip("/")
        self._ensure_sample_video()

    def _ensure_sample_video(self) -> Path:
        sample = self.cache_root / "_fixtures" / "sample.mp4"
        sample.parent.mkdir(parents=True, exist_ok=True)
        if sample.exists() and sample.stat().st_size > 0:
            return sample
        # Minimal valid-ish MP4 free of ffmpeg dependency: write a tiny ftyp+mdat stub
        # Players that need real frames will fail; mock playback serves this file via API.
        # Prefer ffmpeg when available.
        try:
            import subprocess

            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=size=320x240:rate=15",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=3",
                    "-t",
                    "3",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    str(sample),
                ],
                check=True,
                capture_output=True,
                timeout=60,
            )
            logger.info("Generated mock sample video via ffmpeg: %s", sample)
        except Exception:  # noqa: BLE001
            # Fallback: tiny pseudo-mp4 bytes (enough for download smoke tests)
            sample.write_bytes(
                b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
                b"\x00\x00\x00\x08free"
                b"\x00\x00\x00\x08mdat"
                + b"\x00" * 1024
            )
            logger.warning("ffmpeg unavailable; wrote minimal stub sample video")
        return sample

    def _load_index(self) -> None:
        import json

        if not self._index_path.exists():
            return
        try:
            data = json.loads(self._index_path.read_text(encoding="utf-8"))
            for fid, meta in data.get("files", {}).items():
                self._files[fid] = PersonalFile(**meta)
        except Exception:  # noqa: BLE001
            logger.exception("Failed loading mock quark index")

    def _save_index(self) -> None:
        import json

        data = {
            "files": {
                fid: {
                    "file_id": f.file_id,
                    "name": f.name,
                    "path": f.path,
                    "parent_id": f.parent_id,
                    "size": f.size,
                    "exists": f.exists,
                }
                for fid, f in self._files.items()
                if f.exists
            }
        }
        self._index_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    async def test_account(self, ctx: Any = None) -> None:
        return None

    async def get_account_info(self, ctx: Any = None) -> AccountInfo:
        return AccountInfo(
            nickname="Mock Quark User",
            member_type="mock",
            mode="mock",
            raw={"adapter": "MockQuarkAdapter", "warning": "NOT a real Quark account"},
        )

    async def get_storage_info(self, ctx: Any = None) -> StorageInfo:
        used = sum(
            (self.cache_root / Path(f.path).name).stat().st_size
            for f in self._files.values()
            if f.exists and (self.cache_root / Path(f.path).name).exists()
        )
        total = 100 * 1024**3
        return StorageInfo(total_bytes=total, used_bytes=used, free_bytes=total - used)

    async def check_share_file(self, ctx: Any, source: Source) -> ShareFile:
        # Simulate invalid shares
        if source.share_id and "INVALID" in source.share_id.upper():
            return ShareFile(
                file_id=source.share_file_id or "unknown",
                name=source.filename or "unknown",
                available=False,
                message="Demo share marked invalid",
            )
        if source.share_id and source.share_id.endswith("_FAIL_ONCE"):
            # used in tests via fingerprint
            pass
        return ShareFile(
            file_id=source.share_file_id or f"share_{uuid.uuid4().hex[:8]}",
            name=source.filename or "demo.mp4",
            size=1_000_000,
            available=True,
            message="ok",
        )

    async def find_personal_copy(self, ctx: Any, fingerprint: str) -> PersonalFile | None:
        for f in self._files.values():
            if f.exists and fingerprint and fingerprint in (f.path or ""):
                local = self.cache_root / Path(f.path).name
                if local.exists():
                    return f
        # also match file_id == fingerprint
        f = self._files.get(fingerprint)
        if f and f.exists:
            return f
        return None

    async def transfer(
        self, ctx: Any, source: Source, target_folder: str
    ) -> TransferResult:
        transfer_id = f"mock_tx_{uuid.uuid4().hex[:12]}"
        # Fail primary invalid
        share = await self.check_share_file(ctx, source)
        if not share.available:
            self._transfers[transfer_id] = TransferStatus(
                transfer_id=transfer_id,
                status="failed",
                progress=0,
                error_message=share.message or "share unavailable",
            )
            return TransferResult(
                transfer_id=transfer_id,
                status="failed",
                message=share.message,
            )

        self._transfers[transfer_id] = TransferStatus(
            transfer_id=transfer_id, status="running", progress=0.1
        )

        # Simulate async work in background of this call (short sleep)
        await asyncio.sleep(0.3)

        sample = self._ensure_sample_video()
        file_id = f"mock_file_{uuid.uuid4().hex[:12]}"
        safe_name = (source.filename or f"{source.media_file_id or 'video'}.mp4").replace(
            "/", "_"
        )
        if not safe_name.endswith((".mp4", ".mkv", ".ts")):
            safe_name = f"{safe_name}.mp4"
        # Flatten mock storage under cache root by file_id prefix
        dest_name = f"{file_id}_{safe_name}"
        dest = self.cache_root / dest_name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sample, dest)

        rel_path = f"{target_folder.rstrip('/')}/{safe_name}"
        personal = PersonalFile(
            file_id=file_id,
            name=safe_name,
            path=rel_path,
            parent_id="mock_parent",
            size=dest.stat().st_size,
            exists=True,
        )
        self._files[file_id] = personal
        # fingerprint index via media_file_id folder marker file
        if source.media_file_id:
            marker = self.cache_root / f".fp_{source.media_file_id}"
            marker.write_text(file_id, encoding="utf-8")
        self._save_index()

        self._transfers[transfer_id] = TransferStatus(
            transfer_id=transfer_id,
            status="success",
            progress=1.0,
            target_file_id=file_id,
            target_path=rel_path,
        )
        logger.info(
            "Mock transfer completed transfer_id=%s file_id=%s path=%s",
            transfer_id,
            file_id,
            rel_path,
        )
        return TransferResult(
            transfer_id=transfer_id,
            status="success",
            target_file_id=file_id,
            target_path=rel_path,
            message="mock transfer ok",
        )

    async def get_transfer_status(self, ctx: Any, transfer_id: str) -> TransferStatus:
        return self._transfers.get(
            transfer_id,
            TransferStatus(
                transfer_id=transfer_id, status="failed", error_message="unknown transfer"
            ),
        )

    async def get_personal_file(self, ctx: Any, file_id: str) -> PersonalFile:
        f = self._files.get(file_id)
        if not f:
            return PersonalFile(file_id=file_id, name="", path="", exists=False)
        if self.resolve_local_path(file_id) is None:
            f.exists = False
        return f

    async def get_playback_url(self, ctx: Any, file_id: str) -> PlaybackURL:
        f = await self.get_personal_file(ctx, file_id)
        if not f.exists:
            raise FileNotFoundError(f"Mock personal file missing: {file_id}")
        # Serve through our API mock stream endpoint with a short-lived HMAC signature.
        secret = f"{self.settings.secret_key}:{self.settings.play_token}"
        exp, sig = create_mock_stream_signature(file_id, expires_in=300, secret=secret)
        url = f"{self.public_api_base}/api/v1/mock-quark/stream/{file_id}?exp={exp}&sig={sig}"
        return PlaybackURL(url=url, expires_in=300, content_type="video/mp4")

    async def validate_personal_file(
        self,
        ctx: Any,
        file_id: str,
        filename: str | None = None,
    ) -> MediaValidation:
        path = self.resolve_local_path(file_id)
        if path is None or not path.exists():
            return MediaValidation("invalid", "模拟个人文件不存在")
        try:
            with path.open("rb") as stream:
                prefix = stream.read(64)
        except OSError as exc:
            return MediaValidation("unknown", f"读取模拟文件失败：{type(exc).__name__}")
        # The mock generator may write a tiny MP4 while keeping the catalog's
        # requested extension (for example a synthetic .mkv fixture). Infer
        # the container from the bytes so tests model playback rather than
        # reject the fixture for its synthetic name.
        probe_name = filename or path.name
        if prefix.startswith(b"\x1a\x45\xdf\xa3"):
            probe_name = "mock.mkv"
        elif b"ftyp" in prefix[:64]:
            probe_name = "mock.mp4"
        status, message = validate_video_header(probe_name, prefix)
        return MediaValidation(status, message)

    async def delete_personal_file(self, ctx: Any, file_id: str) -> None:
        f = self._files.get(file_id)
        for p in self._iter_matching_paths(file_id):
            p.unlink(missing_ok=True)
        if f:
            f.exists = False
        self._files.pop(file_id, None)
        self._save_index()
        logger.info("Mock personal file deleted file_id=%s", file_id)

    def _iter_matching_paths(self, file_id: str) -> list[Path]:
        if not file_id or not _SAFE_MOCK_FILE_ID_RE.fullmatch(file_id):
            return []
        root = self.cache_root.resolve()
        prefix = f"{file_id}_"
        matches: list[Path] = []
        indexed = self._files.get(file_id)
        if indexed is not None and indexed.name:
            direct = root / f"{file_id}_{Path(indexed.name).name}"
            try:
                resolved = ensure_within(root, direct)
            except ValueError:
                resolved = None
            if resolved is not None and resolved.is_file():
                matches.append(resolved)
        if not matches and root.is_dir():
            for entry in sorted(root.iterdir(), key=lambda p: p.name):
                if not entry.name.startswith(prefix):
                    continue
                try:
                    resolved = ensure_within(root, entry)
                except ValueError:
                    continue
                if resolved.is_file():
                    matches.append(resolved)
        return matches

    def resolve_local_path(self, file_id: str) -> Path | None:
        matches = self._iter_matching_paths(file_id)
        return matches[0] if matches else None

    def find_by_media_file_id(self, media_file_id: str) -> PersonalFile | None:
        marker = self.cache_root / f".fp_{media_file_id}"
        if marker.exists():
            fid = marker.read_text(encoding="utf-8").strip()
            f = self._files.get(fid)
            if f and f.exists and self.resolve_local_path(fid):
                return f
        return None
