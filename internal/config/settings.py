"""Application settings loaded from environment variables."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlsplit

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
    admin_password: str = Field(default="admin123", repr=False)
    access_token_expire_minutes: int = 60 * 24
    play_token: str = Field(default="CLIENT_TOKEN_CHANGE_ME", repr=False)
    encryption_key: str = Field(default="0123456789abcdef0123456789abcdef", repr=False)

    media_library_path: Path = Path("./data/media-library")
    mock_quark_cache_path: Path = Path("./data/mock-quark-cache")
    catalog_path: Path = Path("./data/catalog")
    logs_path: Path = Path("./data/logs")
    seed_path: Path = Path("./seed/catalog.sample.json")

    # Playback
    play_url_cache_ttl: int = 300
    transfer_wait_timeout: int = 90
    transfer_poll_interval: float = 2.0
    playback_mode: str = "redirect"  # redirect | proxy
    playback_proxy_chunk_mode: Literal["auto", "manual"] = "manual"
    playback_proxy_chunk_size_mb: int = Field(default=256, ge=8, le=512)

    # Quark
    quark_adapter_mode: str = "mock"  # mock | direct | real
    quark_cookie: str = Field(default="", repr=False)
    quark_cache_root: str = "/StreamWeaveCache"
    quark_api_base: str = ""  # reserved for real adapter HTTP service
    quark_enabled: bool = True
    quark_expand_batch_size: int = 200
    quark_min_video_size_mb: int = 20

    # TMDB metadata-driven discovery (API Read Access Token)
    tmdb_read_access_token: str = Field(default="", repr=False)
    tmdb_api_key: str = Field(default="", repr=False)
    tmdb_language: str = "zh-CN"
    trending_source: Literal["tmdb", "douban"] = "douban"
    tmdb_sync_interval_hours: int = 24
    tmdb_movie_release_delay_days: int = 60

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
    search_index_prefetch_concurrency: int = 16
    search_index_prefetch_pages_per_channel: int = 10
    search_index_prefetch_interval_minutes: int = 30
    search_index_local_candidate_limit: int = 16
    catalog_supplement_target_concurrency: int = 24
    quark_share_candidate_concurrency: int = 192
    quark_candidates_per_target: int = 8
    catalog_supplement_batch_size: int = 200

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
            ("admin_password", 12),
        ):
            if _is_unsafe_secret(getattr(self, name), minimum):
                invalid.append(name.upper())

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


@lru_cache
def get_settings() -> Settings:
    return Settings()
