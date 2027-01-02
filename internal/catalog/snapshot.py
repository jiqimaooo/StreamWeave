"""Sanitized, allowlist-only catalog snapshot export, import, and security audit.

Exports strictly public catalog metadata and verified public Quark share links
into a streaming gzip-compressed NDJSON archive (`.swsnap.gz`). Personal
credentials, admin accounts, cookies, tokens, local paths, playback history,
personal copies, and operational logs are never queried or written.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal
from urllib.parse import unquote, urlparse

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.config.runtime import get_effective_settings
from internal.db.models import (
    AdminUser,
    CatalogTarget,
    CatalogTargetStatus,
    ItemStatus,
    MediaCredit,
    MediaEpisode,
    MediaFile,
    MediaItem,
    MediaPerson,
    MediaSource,
    MediaType,
    SearchIndexEntry,
    SourceStatus,
    SystemSetting,
)
from internal.discovery.hot_targets import (
    DOUBAN_TOP250_COLLECTION,
    DOUBAN_VARIETY_COLLECTION,
)
from internal.discovery.search_index import SearchCandidate, store_candidates
from internal.security.auth import decrypt_secret

SNAPSHOT_FORMAT_VERSION = 1
SnapshotScope = Literal["full", "curated"]

# Strict allowlist of public share URL pattern (strips any query string / tracking params)
_QUARK_SHARE_RE = re.compile(r"^https?://pan\.quark\.cn/s/([A-Za-z0-9_-]{6,64})(?:[/?#].*)?$", re.I)
# TMDB artwork paths are strictly single-segment root paths (/abc123.jpg) or public image.tmdb.org/t/p/ URLs
_PUBLIC_IMAGE_PATH_RE = re.compile(
    r"^(?:/[A-Za-z0-9_-]{8,64}\.(?:jpg|jpeg|png|webp)|https://image\.tmdb\.org/t/p/[A-Za-z0-9_.\-/]{4,256})$",
    re.I,
)
_SAFE_SHARE_PWD_RE = re.compile(r"^[A-Za-z0-9]{1,8}$")
_SAFE_NODE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

# Generic internal service hostnames that are safe to ignore when extracting private hosts from URLs
_GENERIC_HOSTNAMES = {
    "localhost",
    "127.0.0.1",
    "0.0.0.0",
    "emby",
    "openlist",
    "postgres",
    "postgresql",
    "redis",
    "streamweave-api",
    "streamweave-worker",
    "streamweave-web",
    "streamweave-emby-proxy",
    "sw-api",
    "sw-worker",
    "sw-web",
    "sw-postgres",
    "sw-redis",
    "sw-emby",
    "sw-openlist",
    "api.themoviedb.org",
    "image.tmdb.org",
    "pan.quark.cn",
}

# Strict allowlist for MediaItem.extra_meta public metadata keys
_EXTRA_META_ALLOWLIST = {
    "content_kind",
    "seasons",
    "alternative_titles",
    "aliases",
    "imdb_id",
    "douban_id",
    "original_name",
    "name",
    "title",
    "original_title",
    "release_date",
    "first_air_date",
    "number_of_seasons",
    "number_of_episodes",
    "status",
    "tagline",
    "vote_average",
    "vote_count",
    "region",
    "series_status",
    "metadata_hydrated",
    "metadata_schema_version",
    "publishable",
    "allow_partial_publish",
    "anime_directory_v1",
    "anime_collection",
}

# Strict allowlist for external_ids JSON keys
_EXTERNAL_IDS_ALLOWLIST = {"tmdb_id", "imdb_id", "tvdb_id", "douban_id", "anilist_id"}

# Forbidden patterns that must NEVER appear anywhere inside an exported snapshot
_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_ipv4_192", re.compile(r"(?<!\d)192\.168\.\d{1,3}\.\d{1,3}(?!\d)")),
    ("private_ipv4_10", re.compile(r"(?<!\d)10\.\d{1,3}\.\d{1,3}\.\d{1,3}(?!\d)")),
    ("private_ipv4_172", re.compile(r"(?<!\d)172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}(?!\d)")),
    ("loopback_ip", re.compile(r"(?<!\d)127\.0\.0\.1(?!\d)")),
    ("host_home_path", re.compile(r"(?:/home/[A-Za-z0-9._-]+/|/Users/[A-Za-z0-9._-]+/|/root/|C:\\Users\\)")),
    ("local_media_path", re.compile(r"/data/(?:media-library|logs|catalog|snapshots)/", re.I)),
    ("quark_cookie_key", re.compile(r"(?:__puus|__pus|__kps|__kp|__uid|b-user-id)\s*=", re.I)),
    ("auth_bearer", re.compile(r"(?:Authorization\s*:|Bearer\s+[A-Za-z0-9._\-]{12,})", re.I)),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.")),
    ("url_secret_param", re.compile(r"[?&](?:api_key|play_token|token|access_token|secret|password|cookie)=", re.I)),
    ("basic_auth_url", re.compile(r"https?://[^/\s:@\"']{2,64}:[^/\s:@\"']{2,64}@", re.I)),
    ("db_or_redis_dsn", re.compile(r"(?:postgres(?:ql)?(?:\+\w+)?|redis|mysql)://", re.I)),
    ("private_key_pem", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("telegram_bot_token", re.compile(r"\bbot\d{6,12}:[A-Za-z0-9_\-]{20,}")),
    ("cloud_or_git_token", re.compile(r"\b(?:ghp|gho|ghs|github_pat|xoxb|xoxp|sk)_[A-Za-z0-9_\-]{16,}")),
    ("private_table_leak", re.compile(r'"record_type"\s*:\s*"(?:admin_user|system_setting|personal_copy|transfer_job|playback_log|audit_log)"')),
)
# Combined fast pre-filter regex so clean lines only run a single C-level scan
_FORBIDDEN_ANY_RE = re.compile(
    "|".join(f"(?:{p.pattern})" for _, p in _FORBIDDEN_PATTERNS),
    re.I,
)
_THIRD_PARTY_TEXT_NOISE_RE = re.compile(
    r"(?:\[CloudSaver/[^\]]{1,80}\]|https?://[^\s\"'<>\\]+|(?:t\.me|telegram\.me)/[^\s\"'<>\\]+)",
    re.I,
)
_URL_IN_TITLE_RE = re.compile(r"(?:https?://|t\.me/|telegram\.me/)", re.I)


def sanitize_public_text(text: str | None, *, max_len: int = 2000) -> str | None:
    """Strip third-party ad URLs, Telegram links, and channel tags from public descriptive text."""
    if not text:
        return None
    cleaned = _THIRD_PARTY_TEXT_NOISE_RE.sub(" ", text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if not cleaned:
        return None
    return cleaned[:max_len]


def sanitize_public_share_url(url: str | None) -> tuple[str | None, str | None]:
    """Return canonical public Quark share URL (without query/fragment) and share_id."""
    raw = (url or "").strip()
    if not raw:
        return None, None
    match = _QUARK_SHARE_RE.match(raw)
    if not match:
        return None, None
    share_id = match.group(1)
    return f"https://pan.quark.cn/s/{share_id}", share_id


def sanitize_image_path(path: str | None) -> str | None:
    """Only allow relative TMDB artwork paths or public image.tmdb.org URLs."""
    raw = (path or "").strip()
    if not raw:
        return None
    if _PUBLIC_IMAGE_PATH_RE.match(raw):
        return raw
    return None


def sanitize_extra_meta(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    cleaned: dict[str, Any] = {}
    for key in _EXTRA_META_ALLOWLIST:
        if key not in parsed:
            continue
        val = parsed[key]
        if key == "seasons" and isinstance(val, list):
            safe_seasons = []
            for s in val:
                if not isinstance(s, dict):
                    continue
                safe_seasons.append(
                    {
                        k: s[k]
                        for k in ("season_number", "episode_count", "air_date", "name")
                        if k in s
                    }
                )
            cleaned[key] = safe_seasons
        elif key == "alternative_titles" and isinstance(val, dict):
            titles = val.get("titles") or val.get("results") or []
            if isinstance(titles, list):
                cleaned[key] = {
                    "titles": [
                        {"title": str(t.get("title") or t.get("name") or "").strip()}
                        for t in titles
                        if isinstance(t, dict) and (t.get("title") or t.get("name"))
                    ][:40]
                }
        elif isinstance(val, (str, int, float, bool)) or val is None:
            cleaned[key] = val
        elif isinstance(val, list) and all(isinstance(x, (str, int, float)) for x in val):
            cleaned[key] = val[:40]
    return json.dumps(cleaned, ensure_ascii=False, separators=(",", ":")) if cleaned else None


def sanitize_external_ids(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    cleaned = {
        k: str(v).strip()
        for k, v in parsed.items()
        if k in _EXTERNAL_IDS_ALLOWLIST and v is not None and str(v).strip()
    }
    return json.dumps(cleaned, ensure_ascii=False, separators=(",", ":")) if cleaned else None


def _line_matches_forbidden(line: str) -> list[str]:
    if not _FORBIDDEN_ANY_RE.search(line):
        return []
    hits: list[str] = []
    for name, pattern in _FORBIDDEN_PATTERNS:
        if pattern.search(line):
            hits.append(name)
    return hits


@dataclass
class SnapshotExportSummary:
    output_path: str
    sha256: str
    compressed_bytes: int
    scope: SnapshotScope
    counts: dict[str, int] = field(default_factory=dict)
    skipped_unsafe_rows: int = 0
    skipped_by_rule: dict[str, int] = field(default_factory=dict)


@dataclass
class SnapshotAuditFinding:
    line_number: int
    rule: str
    record_type: str


@dataclass
class SnapshotAuditReport:
    path: str
    sha256: str
    lines_scanned: int
    record_counts: dict[str, int] = field(default_factory=dict)
    findings: list[SnapshotAuditFinding] = field(default_factory=list)
    checked_literal_count: int = 0

    @property
    def passed(self) -> bool:
        return len(self.findings) == 0


async def collect_environment_secrets(session: AsyncSession) -> list[tuple[str, str]]:
    """Collect real runtime secret strings from env/settings/DB strictly for redaction auditing.

    Returned secret literals are used ONLY in-memory to verify zero occurrences in exported snapshots,
    and must NEVER be printed or logged.
    """
    literals: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(label: str, value: str | None, *, min_len: int = 6) -> None:
        raw = (value or "").strip()
        if len(raw) < min_len:
            return
        if raw not in seen:
            seen.add(raw)
            literals.append((label, raw))

    def _add_url_parts(label: str, raw_url: str | None) -> None:
        raw = (raw_url or "").strip()
        if not raw:
            return
        _add(label, raw)
        try:
            parsed = urlparse(raw)
        except ValueError:
            return
        host = (parsed.hostname or "").strip()
        if host and host.lower() not in _GENERIC_HOSTNAMES and len(host) >= 5:
            _add(f"{label}_host", host, min_len=5)
        if parsed.password and len(parsed.password) >= 6:
            _add(f"{label}_pass", parsed.password)
        if parsed.username and len(parsed.username) >= 6 and parsed.username.lower() not in {"postgres", "streamweave", "ubuntu", "admin", "root"}:
            _add(f"{label}_user", parsed.username)

    def _add_cookie_parts(prefix: str, raw_cookie: str | None) -> None:
        cookie_str = (raw_cookie or "").strip()
        if not cookie_str:
            return
        _add(f"{prefix}_full", cookie_str)
        for part in cookie_str.split(";"):
            part = part.strip()
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            key_name = k.strip()
            val = v.strip()
            if len(val) >= 10:
                _add(f"{prefix}_{key_name}", val)
                decoded = unquote(val).strip()
                if decoded != val and len(decoded) >= 10:
                    _add(f"{prefix}_{key_name}_decoded", decoded)

    settings = await get_effective_settings(session)
    _add("secret_key", settings.secret_key)
    _add("encryption_key", settings.encryption_key)
    _add("play_token", settings.play_token)
    _add("admin_password", settings.admin_password)
    _add("tmdb_api_key", settings.tmdb_api_key)
    _add("tmdb_read_access_token", settings.tmdb_read_access_token)
    _add("emby_api_key", settings.emby_api_key)
    _add_url_parts("emby_url", settings.emby_url)
    _add_url_parts("openlist_url", settings.openlist_url)
    _add("openlist_password", settings.openlist_password)
    _add_url_parts("public_api_base", settings.public_api_base)
    _add_url_parts("database_url", settings.database_url)
    _add_url_parts("redis_url", settings.redis_url)
    _add_cookie_parts("quark_cookie", settings.quark_cookie)

    # Scan process environment for any additional sensitive vars
    for env_key, env_val in os.environ.items():
        upper_key = env_key.upper()
        if any(tag in upper_key for tag in ("SECRET", "TOKEN", "PASSWORD", "COOKIE", "API_KEY", "WEBHOOK", "AUTH")):
            _add(f"env_{env_key}", env_val, min_len=8)
        elif upper_key in {"EMBY_URL", "OPENLIST_URL", "PUBLIC_API_BASE", "DATABASE_URL", "REDIS_URL"}:
            _add_url_parts(f"env_{env_key}", env_val)

    # All DB settings (both secret and non-secret URLs/webhook configs) and admin password hashes
    all_setting_rows = (await session.scalars(select(SystemSetting))).all()
    for row in all_setting_rows:
        if not row.value:
            continue
        if row.is_secret:
            _add(f"db_setting_cipher_{row.key}", row.value)
            try:
                plain = decrypt_secret(row.value)
            except Exception:  # noqa: BLE001
                plain = ""
            if not plain:
                continue
            _add(f"db_setting_plain_{row.key}", plain)
            if row.key == "quark_cookie":
                _add_cookie_parts("db_cookie", plain)
            elif plain.startswith("{"):
                try:
                    parsed = json.loads(plain)
                    if isinstance(parsed, dict):
                        for pk, pv in parsed.items():
                            if isinstance(pv, str) and len(pv.strip()) >= 8 and pk in {
                                "webhook_url",
                                "telegram_bot_token",
                                "telegram_chat_id",
                                "feishu_webhook",
                                "feishu_app_id",
                                "feishu_app_secret",
                                "feishu_receive_id",
                                "wecom_webhook",
                            }:
                                _add_url_parts(f"db_notif_{pk}", pv.strip()) if "url" in pk or "webhook" in pk else _add(f"db_notif_{pk}", pv.strip())
                except (TypeError, ValueError):
                    pass
        elif row.key in {"emby_url", "openlist_url", "public_api_base", "webhook_url"}:
            _add_url_parts(f"db_setting_{row.key}", row.value)

    admins = (await session.scalars(select(AdminUser))).all()
    for admin in admins:
        _add("admin_password_hash", admin.password_hash)

    return literals


async def export_catalog_snapshot(
    session: AsyncSession,
    output_path: Path,
    *,
    scope: SnapshotScope = "full",
    include_search_index: bool = True,
    include_credits: bool = True,
    forbidden_literals: list[tuple[str, str]] | None = None,
) -> SnapshotExportSummary:
    """Export a sanitized, allowlist-only catalog snapshot to a `.swsnap.gz` file."""
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_suffix(output_path.suffix + ".tmp")

    # Always collect current environment secrets so accidental leakage is blocked during export itself
    env_secrets = forbidden_literals if forbidden_literals is not None else await collect_environment_secrets(session)

    # 1) Determine selected item IDs by scope
    curated_sources = {
        DOUBAN_TOP250_COLLECTION,
        DOUBAN_VARIETY_COLLECTION,
        "douban_hot",
        "tmdb",
        "anilist_seasonal",
        "anilist_classic_global",
        "anilist_classic_cn",
    }
    target_rows = (
        await session.scalars(
            select(CatalogTarget).where(
                CatalogTarget.status == CatalogTargetStatus.matched,
                CatalogTarget.matched_media_item_id.is_not(None),
            )
        )
    ).all()

    selected_targets: list[CatalogTarget] = []
    curated_item_ids: set[str] = set()
    for t in target_rows:
        ranks = {}
        try:
            ranks = json.loads(t.collection_ranks or "{}")
        except (TypeError, ValueError):
            ranks = {}
        is_curated = (
            t.source in curated_sources
            or DOUBAN_TOP250_COLLECTION in ranks
            or DOUBAN_VARIETY_COLLECTION in ranks
        )
        if scope == "curated":
            if is_curated and t.matched_media_item_id:
                selected_targets.append(t)
                curated_item_ids.add(t.matched_media_item_id)
        else:
            if is_curated and t.matched_media_item_id:
                selected_targets.append(t)

    item_query = select(MediaItem).where(
        MediaItem.status == ItemStatus.active,
        MediaItem.demo_data.is_(False),
        MediaItem.tmdb_id.is_not(None),
    )
    if scope == "curated":
        if not curated_item_ids:
            items: list[MediaItem] = []
        else:
            items = (
                await session.scalars(item_query.where(MediaItem.id.in_(curated_item_ids)))
            ).all()
    else:
        items = (await session.scalars(item_query)).all()

    item_ids = {it.id for it in items}
    selected_targets = [t for t in selected_targets if t.matched_media_item_id in item_ids]

    counts: dict[str, int] = {
        "media_item": 0,
        "media_episode": 0,
        "media_person": 0,
        "media_credit": 0,
        "media_file": 0,
        "media_source": 0,
        "catalog_target": 0,
        "search_index": 0,
    }
    skipped_unsafe = 0
    skipped_by_rule: dict[str, int] = {}

    def _serialize_safe(record_type: str, payload: dict[str, Any]) -> str | None:
        nonlocal skipped_unsafe
        line = json.dumps(
            {"record_type": record_type, "data": payload},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        pattern_hits = _line_matches_forbidden(line)
        if pattern_hits:
            skipped_unsafe += 1
            for hit in pattern_hits:
                key = f"{record_type}:pattern:{hit}"
                skipped_by_rule[key] = skipped_by_rule.get(key, 0) + 1
            return None
        for label, sv in env_secrets:
            if sv in line:
                skipped_unsafe += 1
                key = f"{record_type}:secret:{label}"
                skipped_by_rule[key] = skipped_by_rule.get(key, 0) + 1
                return None
        return line

    with gzip.open(tmp_path, "wt", encoding="utf-8", compresslevel=6) as gz:
        manifest = {
            "record_type": "manifest",
            "data": {
                "format": "streamweave-catalog-snapshot",
                "version": SNAPSHOT_FORMAT_VERSION,
                "scope": scope,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "sanitized": True,
                "artwork_included": False,
            },
        }
        gz.write(json.dumps(manifest, ensure_ascii=False, separators=(",", ":")) + "\n")

        # 2) Media items (strict field allowlist, TMDB-matched clean items only)
        exported_item_ids: set[str] = set()
        for it in items:
            if not it.tmdb_id or not it.title or _URL_IN_TITLE_RE.search(it.title):
                continue
            payload = {
                "id": it.id,
                "media_type": it.media_type.value,
                "title": it.title,
                "original_title": it.original_title,
                "year": it.year,
                "overview": sanitize_public_text(it.overview, max_len=2000),
                "tagline": sanitize_public_text(it.tagline, max_len=300),
                "premiere_date": it.premiere_date.isoformat() if it.premiere_date else None,
                "genres": it.genres,
                "countries": it.countries,
                "studios": it.studios,
                "rating": it.rating,
                "vote_count": it.vote_count,
                "runtime_minutes": it.runtime_minutes,
                "certification": it.certification,
                "original_language": it.original_language,
                "external_ids": sanitize_external_ids(it.external_ids),
                "poster_path": sanitize_image_path(it.poster_path),
                "backdrop_path": sanitize_image_path(it.backdrop_path),
                "tmdb_id": it.tmdb_id,
                "extra_meta": sanitize_extra_meta(it.extra_meta),
            }
            line = _serialize_safe("media_item", payload)
            if line:
                gz.write(line + "\n")
                exported_item_ids.add(it.id)
                counts["media_item"] += 1

        # 3) Media episodes (chunked by item_id)
        item_id_list = sorted(exported_item_ids)
        exported_episode_ids: set[str] = set()
        for offset in range(0, len(item_id_list), 500):
            chunk = item_id_list[offset : offset + 500]
            eps = (
                await session.scalars(
                    select(MediaEpisode).where(MediaEpisode.media_item_id.in_(chunk))
                )
            ).all()
            for ep in eps:
                payload = {
                    "id": ep.id,
                    "media_item_id": ep.media_item_id,
                    "season_number": ep.season_number,
                    "episode_number": ep.episode_number,
                    "title": ep.title,
                    "overview": ep.overview,
                    "air_date": ep.air_date.isoformat() if ep.air_date else None,
                    "runtime_minutes": ep.runtime_minutes,
                    "rating": ep.rating,
                    "vote_count": ep.vote_count,
                    "still_path": sanitize_image_path(ep.still_path),
                    "tmdb_id": ep.tmdb_id,
                }
                line = _serialize_safe("media_episode", payload)
                if line:
                    gz.write(line + "\n")
                    exported_episode_ids.add(ep.id)
                    counts["media_episode"] += 1

        # 4) Media files (strictly NO logical_path or health_detail)
        exported_file_ids: set[str] = set()
        for offset in range(0, len(item_id_list), 500):
            chunk = item_id_list[offset : offset + 500]
            files = (
                await session.scalars(
                    select(MediaFile).where(
                        MediaFile.media_item_id.in_(chunk),
                        MediaFile.status == ItemStatus.active,
                        MediaFile.demo_data.is_(False),
                    )
                )
            ).all()
            for mf in files:
                ep_id = mf.episode_id if mf.episode_id in exported_episode_ids else None
                payload = {
                    "id": mf.id,
                    "media_item_id": mf.media_item_id,
                    "episode_id": ep_id,
                    "filename": mf.filename,
                    "file_size": mf.file_size,
                    "resolution": mf.resolution,
                    "codec": mf.codec,
                    "hdr_type": mf.hdr_type,
                }
                line = _serialize_safe("media_file", payload)
                if line:
                    gz.write(line + "\n")
                    exported_file_ids.add(mf.id)
                    counts["media_file"] += 1

        # 5) Public media sources (strictly verified public Quark share links only)
        file_id_list = sorted(exported_file_ids)
        for offset in range(0, len(file_id_list), 1000):
            chunk = file_id_list[offset : offset + 1000]
            sources = (
                await session.scalars(
                    select(MediaSource).where(
                        MediaSource.media_file_id.in_(chunk),
                        MediaSource.provider == "quark",
                        MediaSource.status == SourceStatus.available,
                        MediaSource.demo_data.is_(False),
                    )
                )
            ).all()
            for src in sources:
                clean_url, clean_sid = sanitize_public_share_url(src.share_url)
                if not clean_url or not clean_sid:
                    continue
                pwd = (src.share_password or "").strip()
                safe_pwd = pwd if (pwd and _SAFE_SHARE_PWD_RE.match(pwd)) else None
                sfid = (src.share_file_id or "").strip()
                safe_sfid = sfid if (sfid and _SAFE_NODE_ID_RE.match(sfid)) else None
                spid = (src.share_parent_id or "").strip()
                safe_spid = spid if (spid and _SAFE_NODE_ID_RE.match(spid)) else None
                payload = {
                    "id": src.id,
                    "media_file_id": src.media_file_id,
                    "provider": "quark",
                    "share_url": clean_url,
                    "share_id": clean_sid,
                    "share_file_id": safe_sfid,
                    "share_parent_id": safe_spid,
                    "share_password": safe_pwd,
                    "priority": src.priority,
                }
                line = _serialize_safe("media_source", payload)
                if line:
                    gz.write(line + "\n")
                    counts["media_source"] += 1

        # 6) Credits & People (optional, public TMDB cast/crew metadata)
        if include_credits:
            needed_person_ids: set[str] = set()
            credit_payloads: list[dict[str, Any]] = []
            for offset in range(0, len(item_id_list), 500):
                chunk = item_id_list[offset : offset + 500]
                credits = (
                    await session.scalars(
                        select(MediaCredit).where(MediaCredit.media_item_id.in_(chunk))
                    )
                ).all()
                for cr in credits:
                    needed_person_ids.add(cr.person_id)
                    credit_payloads.append(
                        {
                            "id": cr.id,
                            "media_item_id": cr.media_item_id,
                            "episode_id": cr.episode_id if cr.episode_id in exported_episode_ids else None,
                            "person_id": cr.person_id,
                            "credit_type": cr.credit_type,
                            "role_name": cr.role_name,
                            "display_order": cr.display_order,
                        }
                    )
            person_id_list = sorted(needed_person_ids)
            exported_person_ids: set[str] = set()
            for offset in range(0, len(person_id_list), 1000):
                chunk = person_id_list[offset : offset + 1000]
                people = (
                    await session.scalars(
                        select(MediaPerson).where(MediaPerson.tmdb_id.in_(chunk))
                    )
                ).all()
                for person in people:
                    payload = {
                        "tmdb_id": person.tmdb_id,
                        "name": person.name,
                        "original_name": person.original_name,
                        "profile_path": sanitize_image_path(person.profile_path),
                    }
                    line = _serialize_safe("media_person", payload)
                    if line:
                        gz.write(line + "\n")
                        exported_person_ids.add(person.tmdb_id)
                        counts["media_person"] += 1
            for cp in credit_payloads:
                if cp["person_id"] not in exported_person_ids:
                    continue
                line = _serialize_safe("media_credit", cp)
                if line:
                    gz.write(line + "\n")
                    counts["media_credit"] += 1

        # 7) Curated chart targets (so Top 250 / Hot charts map immediately after import)
        for target in selected_targets:
            payload = {
                "media_type": target.media_type.value,
                "tmdb_id": target.tmdb_id,
                "title": target.title,
                "year": target.year,
                "source": target.source,
                "source_rank": target.source_rank,
                "collection_ranks": target.collection_ranks,
                "matched_media_item_id": target.matched_media_item_id,
            }
            line = _serialize_safe("catalog_target", payload)
            if line:
                gz.write(line + "\n")
                counts["catalog_target"] += 1

        # 8) Public search index entries (full scope only unless explicitly requested)
        if include_search_index and scope == "full":
            seen_urls: set[str] = set()
            idx_rows = (
                await session.execute(
                    select(
                        SearchIndexEntry.share_url,
                        SearchIndexEntry.raw_title,
                        SearchIndexEntry.normalized_text,
                        SearchIndexEntry.year,
                        SearchIndexEntry.quality_score,
                    ).where(SearchIndexEntry.status == "available")
                )
            ).all()
            for share_url, raw_title, norm_text, year, q_score in idx_rows:
                clean_url, _ = sanitize_public_share_url(share_url)
                if not clean_url or clean_url in seen_urls or not raw_title:
                    continue
                clean_raw_title = sanitize_public_text(raw_title, max_len=600)
                if not clean_raw_title:
                    continue
                clean_norm = re.sub(r"https?pan[a-z0-9]+|tme[a-z0-9]+", "", (norm_text or ""))[:600]
                seen_urls.add(clean_url)
                payload = {
                    "share_url": clean_url,
                    "raw_title": clean_raw_title,
                    "normalized_text": clean_norm,
                    "year": year,
                    "quality_score": int(q_score or 0),
                }
                line = _serialize_safe("search_index", payload)
                if line:
                    gz.write(line + "\n")
                    counts["search_index"] += 1

        # Footer summary inside stream
        gz.write(
            json.dumps(
                {"record_type": "summary", "data": {"counts": counts}},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            + "\n"
        )

    tmp_path.replace(output_path)

    digest = hashlib.sha256()
    with output_path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    sha256 = digest.hexdigest()

    return SnapshotExportSummary(
        output_path=str(output_path),
        sha256=sha256,
        compressed_bytes=output_path.stat().st_size,
        scope=scope,
        counts=counts,
        skipped_unsafe_rows=skipped_unsafe,
        skipped_by_rule=skipped_by_rule,
    )


def audit_snapshot_archive(
    archive_path: Path,
    *,
    forbidden_literals: list[tuple[str, str]] | None = None,
    max_findings: int = 50,
    progress_cb: Callable[[int, str], None] | None = None,
) -> SnapshotAuditReport:
    """Decompress and audit every line of a `.swsnap.gz` snapshot for sensitive leaks."""
    archive_path = Path(archive_path)
    digest = hashlib.sha256()
    with archive_path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)

    literals = forbidden_literals or []
    report = SnapshotAuditReport(
        path=str(archive_path),
        sha256=digest.hexdigest(),
        lines_scanned=0,
        checked_literal_count=len(literals),
    )

    allowed_record_types = {
        "manifest",
        "media_item",
        "media_episode",
        "media_person",
        "media_credit",
        "media_file",
        "media_source",
        "catalog_target",
        "search_index",
        "summary",
    }

    last_emit = 0.0
    last_rtype = ""
    with gzip.open(archive_path, "rt", encoding="utf-8") as gz:
        for line_no, raw_line in enumerate(gz, start=1):
            report.lines_scanned += 1
            line = raw_line.rstrip("\r\n")
            if not line:
                continue
            try:
                parsed = json.loads(line)
                rtype = str(parsed.get("record_type") or "unknown")
            except ValueError:
                rtype = "invalid_json"
                if len(report.findings) < max_findings:
                    report.findings.append(SnapshotAuditFinding(line_no, "invalid_json", rtype))
                continue

            report.record_counts[rtype] = report.record_counts.get(rtype, 0) + 1
            last_rtype = rtype
            if rtype not in allowed_record_types and len(report.findings) < max_findings:
                report.findings.append(SnapshotAuditFinding(line_no, f"disallowed_record_type:{rtype}", rtype))

            # Regex checks
            for rule in _line_matches_forbidden(line):
                if len(report.findings) < max_findings:
                    report.findings.append(SnapshotAuditFinding(line_no, f"pattern:{rule}", rtype))

            # Exact runtime secret literal checks (never logs the literal itself!)
            for label, secret_val in literals:
                if secret_val in line:
                    if len(report.findings) < max_findings:
                        report.findings.append(SnapshotAuditFinding(line_no, f"env_secret:{label}", rtype))

            if progress_cb is not None and (report.lines_scanned % 20000 == 0):
                now = time.monotonic()
                if (now - last_emit) >= 0.35:
                    last_emit = now
                    progress_cb(report.lines_scanned, last_rtype)

    if progress_cb is not None:
        progress_cb(report.lines_scanned, last_rtype or "summary")

    return report


def _parse_date(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


SNAPSHOT_RECORD_LABELS: dict[str, str] = {
    "media_item": "影视作品",
    "media_episode": "剧集分集",
    "media_person": "演职人员",
    "media_credit": "演职员关联",
    "media_file": "媒体文件",
    "media_source": "夸克资源源",
    "catalog_target": "榜单映射",
    "search_index": "搜索索引",
}


async def import_catalog_snapshot(
    session: AsyncSession,
    archive_path: Path,
    *,
    import_search_index: bool = True,
    expected_counts: dict[str, int] | None = None,
    progress_cb: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
) -> dict[str, int]:
    """Safely merge a sanitized `.swsnap.gz` snapshot into the local DB without clobbering existing data."""
    counts = {
        "media_item": 0,
        "media_episode": 0,
        "media_person": 0,
        "media_credit": 0,
        "media_file": 0,
        "media_source": 0,
        "catalog_target": 0,
        "search_index": 0,
    }
    processed_by_type = {k: 0 for k in counts}
    expected_map: dict[str, int] = {}
    if isinstance(expected_counts, dict):
        for k in counts:
            if k == "search_index" and not import_search_index:
                expected_map[k] = 0
            else:
                expected_map[k] = max(0, int(expected_counts.get(k) or 0))
    total_expected = sum(expected_map.values())
    total_processed = 0
    current_type = ""
    current_sample = ""
    last_emit = 0.0

    async def _emit_progress(force: bool = False) -> None:
        nonlocal last_emit
        if progress_cb is None:
            return
        now = time.monotonic()
        if not force and (now - last_emit) < 0.45:
            return
        last_emit = now
        tables_summary = {
            k: {
                "label": SNAPSHOT_RECORD_LABELS[k],
                "processed": processed_by_type[k],
                "inserted": counts[k],
                "total": expected_map.get(k, 0),
            }
            for k in counts
            if k != "search_index" or import_search_index
        }
        payload = {
            "processed": total_processed,
            "total": total_expected,
            "current_type": current_type,
            "current_label": SNAPSHOT_RECORD_LABELS.get(current_type, current_type),
            "current_sample": current_sample,
            "tables": tables_summary,
            "counts": dict(counts),
        }
        res = progress_cb(payload)
        if asyncio.iscoroutine(res):
            await res
    # Load existing primary keys / dedup maps in memory for idempotent merge
    existing_items = set((await session.scalars(select(MediaItem.id))).all())
    existing_tmdb_items = {
        (mt.value, tid): mid
        for mid, mt, tid in (
            await session.execute(
                select(MediaItem.id, MediaItem.media_type, MediaItem.tmdb_id).where(
                    MediaItem.tmdb_id.is_not(None)
                )
            )
        ).all()
    }
    existing_episodes = set((await session.scalars(select(MediaEpisode.id))).all())
    existing_episode_keys: dict[tuple[str, int, int], str] = {
        (mid, int(sn), int(en)): eid
        for eid, mid, sn, en in (
            await session.execute(
                select(
                    MediaEpisode.id,
                    MediaEpisode.media_item_id,
                    MediaEpisode.season_number,
                    MediaEpisode.episode_number,
                )
            )
        ).all()
    }
    existing_people = set((await session.scalars(select(MediaPerson.tmdb_id))).all())
    existing_credits = set((await session.scalars(select(MediaCredit.id))).all())
    existing_files = set((await session.scalars(select(MediaFile.id))).all())
    existing_sources = set((await session.scalars(select(MediaSource.id))).all())
    existing_targets: set[tuple[str, str]] = {
        (mt.value, tid)
        for mt, tid in (
            await session.execute(
                select(CatalogTarget.media_type, CatalogTarget.tmdb_id)
            )
        ).all()
        if tid
    }
    existing_index_urls = set(
        (await session.scalars(select(SearchIndexEntry.share_url))).all()
    )

    item_id_remap: dict[str, str] = {}
    episode_id_remap: dict[str, str] = {}
    pending_ops = 0
    pending_search_batch: list[SearchCandidate] = []

    async def _maybe_flush() -> None:
        nonlocal pending_ops
        pending_ops += 1
        if pending_ops >= 1000:
            await session.flush()
            pending_ops = 0

    async def _flush_search_batch() -> None:
        if not pending_search_batch:
            return
        added = await store_candidates(session, pending_search_batch)
        counts["search_index"] += added
        pending_search_batch.clear()

    with gzip.open(archive_path, "rt", encoding="utf-8") as gz:
        for raw_line in gz:
            line = raw_line.strip()
            if not line:
                continue
            obj = json.loads(line)
            rtype = obj.get("record_type")
            data = obj.get("data") or {}
            if rtype in processed_by_type and (rtype != "search_index" or import_search_index):
                switched = rtype != current_type
                current_type = rtype
                processed_by_type[rtype] += 1
                total_processed += 1
                if switched:
                    current_sample = ""
                    await _emit_progress(force=True)
                elif total_processed % 500 == 0:
                    await _emit_progress(force=False)

            if rtype == "media_item":
                src_id = str(data["id"])
                mtype = MediaType(data["media_type"])
                tmdb_id = data.get("tmdb_id")
                title_str = str(data.get("title") or "").strip()
                if title_str:
                    yr = data.get("year")
                    current_sample = f"{title_str} ({yr})" if yr else title_str
                if src_id in existing_items:
                    item_id_remap[src_id] = src_id
                    continue
                if tmdb_id and (mtype.value, str(tmdb_id)) in existing_tmdb_items:
                    item_id_remap[src_id] = existing_tmdb_items[(mtype.value, str(tmdb_id))]
                    continue
                sanitized_meta_str = sanitize_extra_meta(data.get("extra_meta"))
                if tmdb_id:
                    try:
                        meta_obj = json.loads(sanitized_meta_str or "{}")
                    except (TypeError, ValueError):
                        meta_obj = {}
                    if not isinstance(meta_obj, dict):
                        meta_obj = {}
                    meta_obj.setdefault("metadata_hydrated", True)
                    meta_obj.setdefault("publishable", True)
                    sanitized_meta_str = json.dumps(
                        meta_obj, ensure_ascii=False, separators=(",", ":")
                    )
                session.add(
                    MediaItem(
                        id=src_id,
                        media_type=mtype,
                        title=data["title"],
                        original_title=data.get("original_title"),
                        year=data.get("year"),
                        overview=data.get("overview"),
                        tagline=data.get("tagline"),
                        premiere_date=_parse_date(data.get("premiere_date")),
                        genres=data.get("genres"),
                        countries=data.get("countries"),
                        studios=data.get("studios"),
                        rating=data.get("rating"),
                        vote_count=data.get("vote_count"),
                        runtime_minutes=data.get("runtime_minutes"),
                        certification=data.get("certification"),
                        original_language=data.get("original_language"),
                        external_ids=sanitize_external_ids(data.get("external_ids")),
                        poster_path=sanitize_image_path(data.get("poster_path")),
                        backdrop_path=sanitize_image_path(data.get("backdrop_path")),
                        tmdb_id=tmdb_id,
                        status=ItemStatus.active,
                        demo_data=False,
                        extra_meta=sanitized_meta_str,
                    )
                )
                existing_items.add(src_id)
                if tmdb_id:
                    existing_tmdb_items[(mtype.value, str(tmdb_id))] = src_id
                item_id_remap[src_id] = src_id
                counts["media_item"] += 1
                await _maybe_flush()

            elif rtype == "media_episode":
                ep_id = str(data["id"])
                mapped_item = item_id_remap.get(str(data["media_item_id"]))
                if not mapped_item:
                    continue
                season_num = int(data["season_number"])
                episode_num = int(data["episode_number"])
                if ep_id in existing_episodes:
                    episode_id_remap[ep_id] = ep_id
                    continue
                ep_key = (mapped_item, season_num, episode_num)
                if ep_key in existing_episode_keys:
                    episode_id_remap[ep_id] = existing_episode_keys[ep_key]
                    continue
                session.add(
                    MediaEpisode(
                        id=ep_id,
                        media_item_id=mapped_item,
                        season_number=season_num,
                        episode_number=episode_num,
                        title=data.get("title"),
                        overview=data.get("overview"),
                        air_date=_parse_date(data.get("air_date")),
                        runtime_minutes=data.get("runtime_minutes"),
                        rating=data.get("rating"),
                        vote_count=data.get("vote_count"),
                        still_path=sanitize_image_path(data.get("still_path")),
                        tmdb_id=data.get("tmdb_id"),
                    )
                )
                existing_episodes.add(ep_id)
                existing_episode_keys[ep_key] = ep_id
                episode_id_remap[ep_id] = ep_id
                counts["media_episode"] += 1
                await _maybe_flush()

            elif rtype == "media_person":
                pid = str(data["tmdb_id"])
                if pid in existing_people:
                    continue
                session.add(
                    MediaPerson(
                        tmdb_id=pid,
                        name=data["name"],
                        original_name=data.get("original_name"),
                        profile_path=sanitize_image_path(data.get("profile_path")),
                    )
                )
                existing_people.add(pid)
                counts["media_person"] += 1
                await _maybe_flush()

            elif rtype == "media_credit":
                cid = str(data["id"])
                mapped_item = item_id_remap.get(str(data.get("media_item_id") or ""))
                pid = str(data.get("person_id") or "")
                if not mapped_item or cid in existing_credits or pid not in existing_people:
                    continue
                ep_id = data.get("episode_id")
                mapped_ep = (
                    episode_id_remap.get(str(ep_id))
                    or (str(ep_id) if str(ep_id) in existing_episodes else None)
                    if ep_id
                    else None
                )
                session.add(
                    MediaCredit(
                        id=cid,
                        media_item_id=mapped_item,
                        episode_id=mapped_ep,
                        person_id=pid,
                        credit_type=data["credit_type"],
                        role_name=data.get("role_name"),
                        display_order=int(data.get("display_order") or 0),
                    )
                )
                existing_credits.add(cid)
                counts["media_credit"] += 1
                await _maybe_flush()

            elif rtype == "media_file":
                fid = str(data["id"])
                mapped_item = item_id_remap.get(str(data["media_item_id"]))
                if not mapped_item or fid in existing_files:
                    continue
                ep_id = data.get("episode_id")
                mapped_ep = (
                    episode_id_remap.get(str(ep_id))
                    or (str(ep_id) if str(ep_id) in existing_episodes else None)
                    if ep_id
                    else None
                )
                session.add(
                    MediaFile(
                        id=fid,
                        media_item_id=mapped_item,
                        episode_id=mapped_ep,
                        filename=data["filename"],
                        file_size=data.get("file_size"),
                        resolution=data.get("resolution"),
                        codec=data.get("codec"),
                        hdr_type=data.get("hdr_type"),
                        status=ItemStatus.active,
                        demo_data=False,
                    )
                )
                existing_files.add(fid)
                counts["media_file"] += 1
                await _maybe_flush()

            elif rtype == "media_source":
                sid = str(data["id"])
                mf_id = str(data["media_file_id"])
                if sid in existing_sources or mf_id not in existing_files:
                    continue
                clean_url, clean_share_id = sanitize_public_share_url(data.get("share_url"))
                if not clean_url or not clean_share_id:
                    continue
                session.add(
                    MediaSource(
                        id=sid,
                        media_file_id=mf_id,
                        provider="quark",
                        source_channel="snapshot",
                        share_url=clean_url,
                        share_id=clean_share_id,
                        share_file_id=data.get("share_file_id"),
                        share_parent_id=data.get("share_parent_id"),
                        share_password=data.get("share_password"),
                        priority=int(data.get("priority") or 100),
                        status=SourceStatus.available,
                        demo_data=False,
                    )
                )
                existing_sources.add(sid)
                counts["media_source"] += 1
                await _maybe_flush()

            elif rtype == "catalog_target":
                mtype = MediaType(data["media_type"])
                tmdb_id = str(data["tmdb_id"])
                mapped_item = item_id_remap.get(str(data.get("matched_media_item_id") or ""))
                if not mapped_item or (mtype.value, tmdb_id) in existing_targets:
                    continue
                session.add(
                    CatalogTarget(
                        media_type=mtype,
                        tmdb_id=tmdb_id,
                        title=data["title"],
                        year=data.get("year"),
                        source=data.get("source") or "snapshot",
                        source_rank=data.get("source_rank"),
                        collection_ranks=data.get("collection_ranks"),
                        status=CatalogTargetStatus.matched,
                        matched_media_item_id=mapped_item,
                    )
                )
                existing_targets.add((mtype.value, tmdb_id))
                counts["catalog_target"] += 1
                await _maybe_flush()

            elif rtype == "search_index" and import_search_index:
                clean_url, _ = sanitize_public_share_url(data.get("share_url"))
                if not clean_url or clean_url in existing_index_urls:
                    continue
                raw_t = str(data.get("raw_title") or "")[:600]
                if raw_t:
                    current_sample = raw_t[:60]
                pending_search_batch.append(
                    SearchCandidate(
                        title=raw_t,
                        share_url=clean_url,
                        source_channel="snapshot",
                    )
                )
                existing_index_urls.add(clean_url)
                if len(pending_search_batch) >= 500:
                    await _flush_search_batch()
                    await _emit_progress(force=False)

    await _flush_search_batch()
    await session.flush()
    await _emit_progress(force=True)
    return counts
