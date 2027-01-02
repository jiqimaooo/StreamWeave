"""Application settings loaded from environment variables."""

from __future__ import annotations

from difflib import get_close_matches
from functools import lru_cache
import logging
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlsplit

from dotenv import dotenv_values
from pydantic import Field, ValidationError, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    app_name: str = "StreamWeave"
    app_env: str = "production"
    debug: bool = False
    api_host: str = "0.0.0.0"
    api_port: int = 8080
    public_api_base: str = "http://localhost:8080"

    database_url: str = Field(
        default="postgresql+asyncpg://streamweave:streamweave@localhost:5432/streamweave",
        repr=False,
    )
    database_url_sync: str = Field(default="", repr=False)
    redis_url: str = Field(default="redis://localhost:6379/0", repr=False)

    # Fixed values support explicitly selected development/test environments only.
    secret_key: str = Field(
        default="change-me-in-production-use-long-random-string", repr=False
    )
    admin_username: str = "admin"
    admin_password: str = Field(default="admin", repr=False)
    access_token_expire_minutes: int = 60 * 24 * 30
    access_token_renew_interval_minutes: int = Field(default=60, ge=0, le=60 * 24 * 15)
    play_token: str = Field(default="CLIENT_TOKEN_CHANGE_ME", repr=False)
    encryption_key: str = Field(default="0123456789abcdef0123456789abcdef", repr=False)

    media_library_path: Path = Path("./data/media-library")
    mock_quark_cache_path: Path = Path("./data/mock-quark-cache")
    catalog_path: Path = Path("./data/catalog")
    logs_path: Path = Path("./data/logs")
    seed_path: Path = Path("./seed/catalog.sample.json")

    # Playback
    play_url_cache_ttl: int = Field(default=300, ge=1, le=3600)
    transfer_wait_timeout: int = Field(default=90, ge=1, le=600)
    transfer_poll_interval: float = Field(default=2.0, ge=0.05, le=60.0)
    playback_mode: Literal["redirect", "proxy"] = "redirect"
    playback_proxy_chunk_mode: Literal["auto", "manual"] = "manual"
    playback_proxy_chunk_size_mb: int = Field(default=256, ge=8, le=512)

    # Quark
    quark_adapter_mode: str = "mock"  # mock | direct | real
    quark_cookie: str = Field(default="", repr=False)
    quark_cache_root: str = "/StreamWeaveCache"
    quark_api_base: str = ""  # reserved for real adapter HTTP service
    quark_enabled: bool = True
    quark_expand_batch_size: int = Field(default=200, ge=1, le=2000)
    quark_min_video_size_mb: int = Field(default=20, ge=0, le=10240)

    # Quark seed bundle bootstrap (public share folder with manifest.json + snapshot + artwork)
    seed_bundle_share_url: str = ""
    seed_bundle_share_password: str = ""
    seed_bundle_temp_dir: str = "/StreamWeaveCache/_seed_tmp"

    # TMDB metadata-driven discovery (API Read Access Token)
    tmdb_read_access_token: str = Field(default="", repr=False)
    tmdb_api_key: str = Field(default="", repr=False)
    tmdb_language: str = "zh-CN"
    trending_source: Literal["tmdb", "douban"] = "douban"
    tmdb_sync_interval_hours: int = 24
    tmdb_movie_release_delay_days: int = Field(default=60, ge=0, le=3650)

    # Douban personal wish list -> Emby collection sync
    douban_user_id: str = ""
    douban_cookie: str = Field(default="", repr=False)
    douban_wish_collection_name: str = "豆瓣想看"
    douban_wish_emby_user_id: str = ""
    douban_wish_auto_subscribe: bool = True
    douban_wish_sync_removals: bool = True
    douban_wish_max_items: int = Field(default=500, ge=10, le=2000)

    # Douban curated chart collections -> Emby BoxSet switches
    douban_enabled_collections: str = '["douban_top250"]'
    douban_collections_show_rank_prefix: bool = True
    douban_collections_auto_supplement: bool = False
    douban_collections_poster_style: Literal[
        "douban_list", "douban_stack", "douban_minimal", "emby_native"
    ] = "douban_list"

    # AniList candidate discovery (public GraphQL; no credentials required)
    anilist_api_url: str = "https://graphql.anilist.co"
    anilist_timeout_seconds: float = 20.0
    anilist_max_retries: int = 4
    anilist_min_request_interval_seconds: float = 2.05
    anime_seasonal_limit: int = 50
    anime_classic_global_limit: int = 80
    anime_classic_cn_limit: int = 20

    # Independent public-channel search -> Quark
    search_channel_concurrency: int = 96
    search_index_prefetch_enabled: bool = True
    search_index_prefetch_concurrency: int = Field(default=16, ge=1, le=64)
    search_index_prefetch_pages_per_channel: int = 10
    search_index_prefetch_interval_minutes: int = 30
    search_index_local_candidate_limit: int = 16
    catalog_supplement_target_concurrency: int = Field(default=4, ge=1, le=128)
    quark_share_candidate_concurrency: int = Field(default=4, ge=1, le=512)
    quark_candidates_per_target: int = 8
    catalog_supplement_batch_size: int = Field(default=20, ge=1, le=2000)

    # OpenList
    openlist_url: str = "http://openlist:5244"
    openlist_username: str = "admin"
    openlist_password: str = Field(default="", repr=False)
    openlist_webdav_user: str = "emby"
    openlist_webdav_password: str = Field(default="", repr=False)
    openlist_media_mount: str = "/Media"

    # WebDAV / rclone
    webdav_url: str = "http://openlist:5244/dav"
    webdav_mount_path: Path = Path("./data/webdav-mount")
    rclone_remote_name: str = "openlist"

    # Emby
    emby_url: str = "http://emby:8096"
    emby_api_key: str = Field(default="", repr=False)
    emby_movie_library_id: str = ""
    emby_tv_library_id: str = ""
    emby_anime_library_id: str = ""
    emby_refresh_debounce_seconds: int = 15

    # CORS
    cors_origins: str = "http://localhost:5173,http://localhost:3000,http://localhost:8080"

    # Build metadata & online updater sidecar
    app_version: str = ""
    app_git_sha: str = ""
    app_build_time: str = ""
    app_build_source: str = "local"
    streamweave_install_mode: str = "source"
    streamweave_image_registry: str = "ghcr.io/jiqimaooo"
    streamweave_image_tag: str = "latest"
    streamweave_github_repo: str = "jiqimaooo/StreamWeave"
    updater_url: str = ""
    updater_secret: str = Field(default="", repr=False)

    # Rate limit
    rate_limit_per_minute: int = Field(default=120, ge=1, le=10000)

    @model_validator(mode="after")
    def require_deployment_secrets(self) -> Settings:
        if not self.database_url_sync:
            self.database_url_sync = self.database_url.replace(
                "postgresql+asyncpg://", "postgresql://", 1
            ).replace("sqlite+aiosqlite://", "sqlite://", 1)
        if self.app_env.strip().lower() in {"development", "test"}:
            return self

        invalid = []
        for name, minimum in (
            ("secret_key", 32),
            ("encryption_key", 32),
            ("play_token", 32),
        ):
            if _is_unsafe_secret(getattr(self, name), minimum):
                invalid.append(name.upper())

        admin_pwd = self.admin_password.strip()
        admin_pwd_lower = admin_pwd.lower()
        if not admin_pwd or any(
            marker in admin_pwd_lower
            for marker in ("change-me", "change_me", "changeme", "replace-me", "replace_me")
        ):
            invalid.append("ADMIN_PASSWORD")

        for name in ("database_url", "database_url_sync"):
            value = getattr(self, name)
            try:
                parsed = urlsplit(value)
                invalid_url = not parsed.scheme or (
                    parsed.scheme.startswith("postgres")
                    and _is_unsafe_secret(unquote(parsed.password or ""), 16)
                )
            except ValueError:
                invalid_url = True
            if invalid_url:
                invalid.append(name.upper())
        if invalid:
            raise ValueError(
                "Unsafe deployment configuration: " + ", ".join(invalid)
                + ". Set unique random secrets; fixed defaults are permitted only "
                "with APP_ENV=development or APP_ENV=test."
            )
        return self

    @model_validator(mode="wrap")
    @classmethod
    def redact_validation_inputs(cls, values, handler):
        try:
            return handler(values)
        except ValidationError as exc:
            # hide_input_in_errors protects text; removing inputs also protects JSON/errors().
            raise ValidationError.from_exception_data(
                cls.__name__,
                exc.errors(include_input=False, include_url=False),
                hide_input=True,
            ) from None

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


def _is_unsafe_secret(value: str, minimum_length: int) -> bool:
    normalized = value.strip().lower()
    return (
        len(value.strip()) < minimum_length
        or normalized == "0123456789abcdef0123456789abcdef"
        or any(
            marker in normalized
            for marker in ("change-me", "change_me", "changeme", "replace-me", "replace_me")
        )
    )


_KNOWN_EXTERNAL_ENV_KEYS = frozenset(
    {
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "POSTGRES_DB",
        "WEB_PORT",
        "EMBY_HOST_BIND",
        "EMBY_UPSTREAM_URL",
        "EMBY_PROXY_PORT",
        "EMBY_PROXY_LOG_DEDUP",
        "EMBY_PROXY_COLLECTION_CACHE_TTL",
        "EMBY_UID",
        "EMBY_GID",
        "EMBY_GIDLIST",
        "COMPOSE_PROFILES",
        "COMPOSE_FILE",
        "FORWARDED_ALLOW_IPS",
        "API_PROXY_IP",
        "API_PROXY_SUBNET",
        "WEB_PROXY_IP",
        "STREAMWEAVE_API_IMAGE",
        "STREAMWEAVE_UPDATER_IMAGE",
        "STREAMWEAVE_HOST_DIR",
        "UPDATER_ENABLED",
        "GITHUB_TOKEN",
        "TZ",
    }
)


def warn_unknown_env_keys(env_file: Path | str = ".env") -> list[str]:
    """Warn on unrecognized keys in .env (logging names only, never values) without blocking startup."""
    path = Path(env_file)
    if not path.is_file():
        return []
    try:
        parsed = dotenv_values(path)
    except OSError:
        return []
    known_fields = {name.upper() for name in Settings.model_fields}
    allowed = known_fields | _KNOWN_EXTERNAL_ENV_KEYS
    unknown = sorted(key for key in parsed if key and key.upper() not in allowed)
    if unknown:
        log = logging.getLogger(__name__)
        suggestions: list[str] = []
        for key in unknown:
            matches = get_close_matches(key.upper(), sorted(known_fields), n=1, cutoff=0.75)
            suggestions.append(f"{key} (did you mean {matches[0]}?)" if matches else key)
        log.warning(
            "Unrecognized keys in %s ignored by Settings: %s",
            path.name,
            ", ".join(suggestions),
        )
    return unknown


@lru_cache
def get_settings() -> Settings:
    return Settings()
