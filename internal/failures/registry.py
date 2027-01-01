"""Filesystem-backed failure quarantine for operator-visible retry state."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from internal.common.logging import redact_text, safe_dict
from internal.common.paths import atomic_write_text, sanitize_name
from internal.config.settings import Settings, get_settings


FAILURE_CATEGORIES = {
    "resource": "资源获取失败",
    "share_expand": "分享拆分失败",
    "generate": "目录生成失败",
    "emby_metadata": "Emby刮削失败",
    "anime_search": "搜索失败",
}


class FailureRegistry:
    """Create human-readable markers and remove them when a retry succeeds."""

    def __init__(self, settings: Settings | None = None):
        settings = settings or get_settings()
        self.root = Path(settings.media_library_path).expanduser().resolve() / "处理失败"

    @staticmethod
    def _digest(stable_key: str) -> str:
        return hashlib.sha1(stable_key.encode("utf-8")).hexdigest()[:12]

    @staticmethod
    def _entry_dir_name(stable_key: str) -> str:
        return sanitize_name(stable_key.replace(":", "-"), max_len=96, max_bytes=120)

    def _category_dir(self, kind: str) -> Path:
        return self.root / FAILURE_CATEGORIES.get(kind, sanitize_name(kind))

    def _find_marker(self, kind: str, stable_key: str) -> Path | None:
        category = self._category_dir(kind)
        if kind == "anime_search":
            marker = category / self._entry_dir_name(stable_key) / "诊断信息.json"
            return marker if marker.is_file() else None
        suffix = f" [{self._digest(stable_key)}].json"
        if not category.is_dir():
            return None
        return next(
            (path for path in category.iterdir() if path.is_file() and path.name.endswith(suffix)),
            None,
        )

    def record(
        self,
        kind: str,
        stable_key: str,
        title: str,
        reason: str,
        *,
        detail: dict | None = None,
    ) -> Path:
        category = self._category_dir(kind)
        category.mkdir(parents=True, exist_ok=True)
        existing = self._find_marker(kind, stable_key)
        previous: dict = {}
        if existing:
            try:
                loaded = json.loads(existing.read_text(encoding="utf-8"))
                previous = loaded if isinstance(loaded, dict) else {}
            except (OSError, ValueError):
                previous = {}
        now = datetime.now(timezone.utc).isoformat()
        digest = self._digest(stable_key)
        marker = (
            category / self._entry_dir_name(stable_key) / "诊断信息.json"
            if kind == "anime_search"
            else category
            / f"{sanitize_name(title, max_len=140, max_bytes=180)} [{digest}].json"
        )
        marker.parent.mkdir(parents=True, exist_ok=True)
        if existing and existing != marker:
            existing.unlink(missing_ok=True)
        payload = {
            "stable_key": stable_key,
            "title": title,
            "failure_type": FAILURE_CATEGORIES.get(kind, kind),
            "reason": redact_text(str(reason))[:2000],
            "attempts": int(previous.get("attempts") or 0) + 1,
            "first_failed_at": previous.get("first_failed_at") or now,
            "last_failed_at": now,
            "detail": safe_dict(detail or {}),
        }
        atomic_write_text(marker, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        return marker

    def resolve(self, kind: str, stable_key: str) -> bool:
        marker = self._find_marker(kind, stable_key)
        if marker is None:
            return False
        marker.unlink(missing_ok=True)
        category = self._category_dir(kind)
        if kind == "anime_search":
            try:
                marker.parent.rmdir()
            except OSError:
                pass
        try:
            category.rmdir()
        except OSError:
            pass
        try:
            self.root.rmdir()
        except OSError:
            pass
        return True

    def counts(self) -> dict[str, int]:
        return {
            kind: len(
                list(
                    self._category_dir(kind).rglob("诊断信息.json")
                    if kind == "anime_search"
                    else self._category_dir(kind).glob("*.json")
                )
            )
            for kind in FAILURE_CATEGORIES
        }
