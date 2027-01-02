"""Database-backed runtime settings with environment defaults."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.logging import get_logger
from internal.config.settings import Settings, get_settings
from internal.db.models import SystemSetting
from internal.security.auth import decrypt_secret

logger = get_logger(__name__)

SECRET_KEYS = {
    "quark_cookie",
    "tmdb_read_access_token",
    "tmdb_api_key",
    "douban_cookie",
    "emby_api_key",
    "openlist_password",
    "openlist_webdav_password",
}

EDITABLE_KEYS = {
    "quark_cookie",
    "play_url_cache_ttl",
    "quark_min_video_size_mb",
    "tmdb_read_access_token",
    "tmdb_api_key",
    "tmdb_language",
    "trending_source",
    "tmdb_movie_release_delay_days",
    "douban_user_id",
    "douban_cookie",
    "douban_wish_collection_name",
    "douban_wish_emby_user_id",
    "douban_wish_auto_subscribe",
    "douban_wish_sync_removals",
    "douban_wish_max_items",
    "douban_enabled_collections",
    "douban_collections_show_rank_prefix",
    "douban_collections_auto_supplement",
    "douban_collections_poster_style",
    "emby_url",
    "emby_api_key",
    "openlist_url",
    "openlist_username",
    "openlist_password",
    "webdav_url",
    "openlist_webdav_user",
    "openlist_webdav_password",
    "playback_mode",
    "playback_proxy_chunk_mode",
    "playback_proxy_chunk_size_mb",
    "transfer_wait_timeout",
    "transfer_poll_interval",
    "catalog_supplement_target_concurrency",
    "quark_share_candidate_concurrency",
    "catalog_supplement_batch_size",
    "search_index_prefetch_concurrency",
    "seed_bundle_share_url",
    "seed_bundle_share_password",
}


async def get_effective_settings(session: AsyncSession) -> Settings:
    base = get_settings()
    rows = (
        await session.execute(
            select(SystemSetting).where(SystemSetting.key.in_(EDITABLE_KEYS))
        )
    ).scalars().all()
    updates: dict[str, object] = {}
    for row in rows:
        value = row.value or ""
        if row.is_secret and value:
            try:
                value = decrypt_secret(value)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Failed to decrypt runtime setting key=%s; falling back to default",
                    row.key,
                )
                continue
        updates[row.key] = value
    base_dump = base.model_dump()
    try:
        return Settings.model_validate({**base_dump, **updates})
    except Exception:  # noqa: BLE001
        safe_updates: dict[str, object] = {}
        for key, value in updates.items():
            try:
                Settings.model_validate({**base_dump, **safe_updates, key: value})
                safe_updates[key] = value
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Invalid runtime setting key=%s in DB; falling back to default",
                    key,
                )
        return Settings.model_validate({**base_dump, **safe_updates})


def settings_fingerprint(settings: Settings) -> tuple[str, ...]:
    return (
        settings.quark_adapter_mode,
        settings.quark_cookie,
        settings.quark_api_base,
        settings.quark_cache_root,
        str(settings.mock_quark_cache_path),
        str(settings.quark_min_video_size_mb),
        settings.public_api_base,
    )
