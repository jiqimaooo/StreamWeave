"""Runtime version and build metadata helpers for StreamWeave."""

from __future__ import annotations

from datetime import datetime
from functools import lru_cache
import os
from pathlib import Path
import re
import tomllib
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")


@lru_cache(maxsize=1)
def get_pyproject_version() -> str:
    pyproject = PROJECT_ROOT / "pyproject.toml"
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        version = str(data.get("project", {}).get("version") or "").strip()
        if version:
            return version
    except Exception:  # noqa: BLE001
        pass
    return "1.0.0"


def parse_semver(value: str | None) -> tuple[int, int, int] | None:
    if not value:
        return None
    match = SEMVER_RE.match(value.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def parse_iso_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def get_build_info(settings: Any | None = None) -> dict[str, Any]:
    base_version = get_pyproject_version()
    app_version = (
        (getattr(settings, "app_version", "") if settings is not None else "")
        or os.environ.get("APP_VERSION", "")
    ).strip() or base_version
    git_sha = (
        (getattr(settings, "app_git_sha", "") if settings is not None else "")
        or os.environ.get("APP_GIT_SHA", "")
    ).strip()
    build_time = (
        (getattr(settings, "app_build_time", "") if settings is not None else "")
        or os.environ.get("APP_BUILD_TIME", "")
    ).strip()
    build_source = (
        (getattr(settings, "app_build_source", "") if settings is not None else "")
        or os.environ.get("APP_BUILD_SOURCE", "")
    ).strip() or "local"

    install_mode = (
        (getattr(settings, "streamweave_install_mode", "") if settings is not None else "")
        or os.environ.get("STREAMWEAVE_INSTALL_MODE", "")
    ).strip().lower()
    if install_mode not in {"prebuilt", "source"}:
        install_mode = "prebuilt" if build_source == "ghcr" else "source"

    image_registry = (
        (getattr(settings, "streamweave_image_registry", "") if settings is not None else "")
        or os.environ.get("STREAMWEAVE_IMAGE_REGISTRY", "")
    ).strip() or "ghcr.io/jiqimaooo"
    image_tag = (
        (getattr(settings, "streamweave_image_tag", "") if settings is not None else "")
        or os.environ.get("STREAMWEAVE_IMAGE_TAG", "")
    ).strip() or "latest"
    github_repo = (
        (getattr(settings, "streamweave_github_repo", "") if settings is not None else "")
        or os.environ.get("STREAMWEAVE_GITHUB_REPO", "")
    ).strip() or "jiqimaooo/StreamWeave"

    return {
        "version": app_version,
        "base_version": base_version,
        "git_sha": git_sha,
        "short_sha": git_sha[:7] if git_sha else "",
        "build_time": build_time,
        "build_source": build_source,
        "install_mode": install_mode,
        "image_registry": image_registry,
        "image_tag": image_tag,
        "github_repo": github_repo,
    }


def is_remote_newer(current: dict[str, Any], remote: dict[str, Any] | None) -> bool:
    """Determine conservatively whether the remote build/release is newer than current."""
    if not remote:
        return False

    cur_sha = str(current.get("git_sha") or "").strip().lower()
    rem_sha = str(remote.get("git_sha") or "").strip().lower()
    if cur_sha and rem_sha:
        min_len = min(len(cur_sha), len(rem_sha), 7)
        if min_len >= 7 and cur_sha[:min_len] == rem_sha[:min_len]:
            return False
        cur_dt = parse_iso_timestamp(current.get("build_time"))
        rem_dt = parse_iso_timestamp(remote.get("build_time"))
        if cur_dt and rem_dt:
            return rem_dt > cur_dt
        cur_sv = parse_semver(current.get("version"))
        rem_sv = parse_semver(remote.get("version"))
        if cur_sv and rem_sv and rem_sv != cur_sv:
            return rem_sv > cur_sv
        return True

    cur_sv = parse_semver(current.get("version")) or parse_semver(current.get("base_version"))
    rem_sv = parse_semver(remote.get("version")) or parse_semver(remote.get("tag"))
    if cur_sv and rem_sv:
        return rem_sv > cur_sv
    return False
