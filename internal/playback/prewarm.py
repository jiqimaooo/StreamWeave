"""Background prewarming for the episode following a successful playback."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
import re
from time import monotonic

import httpx
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.logging import get_logger
from internal.config.runtime import get_effective_settings
from internal.config.settings import Settings
from internal.db.base import get_session_factory
from internal.db.models import ItemStatus, MediaEpisode, MediaFile, MediaItem
from internal.transfer.service import TransferService
from internal.playback.health import refresh_passive_health

logger = get_logger(__name__)

_scheduled: set[str] = set()
_suppress_scheduling: set[str] = set()
_probe_notify_suppress_until: dict[str, float] = {}
_tasks: set[asyncio.Task] = set()
_completed_until: dict[str, float] = {}
_PREWARM_COOLDOWN_SECONDS = 600
_PREWARM_NOTIFY_SUPPRESS_SECONDS = 20.0
_PREWARM_TIMEOUT_SECONDS = 300
_MAX_PREWARM_TASKS = 4
_MAX_PREWARM_STATE_ENTRIES = 512


def _prune_prewarm_state(now: float | None = None) -> None:
    current = monotonic() if now is None else now
    for key in list(_probe_notify_suppress_until):
        if _probe_notify_suppress_until[key] <= current:
            _probe_notify_suppress_until.pop(key, None)
    if len(_probe_notify_suppress_until) > _MAX_PREWARM_STATE_ENTRIES:
        excess = len(_probe_notify_suppress_until) - _MAX_PREWARM_STATE_ENTRIES
        for key, _ in sorted(_probe_notify_suppress_until.items(), key=lambda kv: kv[1])[:excess]:
            _probe_notify_suppress_until.pop(key, None)

    for key in list(_completed_until):
        if _completed_until[key] <= current:
            _completed_until.pop(key, None)
            _scheduled.discard(key)
    if len(_completed_until) > _MAX_PREWARM_STATE_ENTRIES:
        excess = len(_completed_until) - _MAX_PREWARM_STATE_ENTRIES
        for key, _ in sorted(_completed_until.items(), key=lambda kv: kv[1])[:excess]:
            _completed_until.pop(key, None)
            _scheduled.discard(key)


def is_prewarming_media_file(
    media_file_id: str,
    *,
    include_recent_probe: bool = False,
) -> bool:
    """Return True while a media file is actively being prewarmed (or just probed by Emby)."""
    if not media_file_id:
        return False
    if media_file_id in _suppress_scheduling:
        return True
    if not include_recent_probe:
        return False
    now = monotonic()
    _prune_prewarm_state(now)
    return _probe_notify_suppress_until.get(media_file_id, 0.0) > now


@dataclass
class NextEpisode:
    media_file_id: str
    episode_id: str
    title: str
    logical_path: str | None
    season_number: int
    episode_number: int


async def find_next_episode(
    session: AsyncSession,
    media_file_id: str,
) -> NextEpisode | None:
    current = (
        await session.execute(
            select(MediaFile, MediaEpisode)
            .join(MediaEpisode, MediaFile.episode_id == MediaEpisode.id)
            .where(MediaFile.id == media_file_id)
        )
    ).one_or_none()
    if current is None:
        return None

    _, current_episode = current
    next_row = (
        await session.execute(
            select(MediaFile, MediaEpisode, MediaItem)
            .join(MediaEpisode, MediaFile.episode_id == MediaEpisode.id)
            .join(MediaItem, MediaFile.media_item_id == MediaItem.id)
            .where(
                MediaEpisode.media_item_id == current_episode.media_item_id,
                MediaFile.status == ItemStatus.active,
                or_(
                    MediaEpisode.season_number > current_episode.season_number,
                    and_(
                        MediaEpisode.season_number == current_episode.season_number,
                        MediaEpisode.episode_number > current_episode.episode_number,
                    ),
                ),
            )
            .order_by(
                MediaEpisode.season_number,
                MediaEpisode.episode_number,
                MediaFile.created_at,
            )
            .limit(1)
        )
    ).one_or_none()
    if next_row is None:
        return None

    media_file, episode, item = next_row
    return NextEpisode(
        media_file_id=media_file.id,
        episode_id=episode.id,
        title=item.title,
        logical_path=media_file.logical_path,
        season_number=episode.season_number,
        episode_number=episode.episode_number,
    )


async def _published_media_file_id(
    session: AsyncSession,
    settings: Settings,
    episode: NextEpisode,
) -> str:
    """Return the media id currently published in the episode's STRM file."""
    if not episode.logical_path:
        return episode.media_file_id
    try:
        root = Path(settings.media_library_path).expanduser().resolve()
        path = (root / episode.logical_path).resolve()
        if not path.is_relative_to(root):
            return episode.media_file_id
        match = re.search(
            r"/api/v1/play/([^/?#\s]+)",
            path.read_text(encoding="utf-8"),
        )
    except (OSError, UnicodeError):
        return episode.media_file_id
    if match is None:
        return episode.media_file_id

    published_id = match.group(1)
    belongs_to_episode = (
        await session.execute(
            select(MediaFile.id).where(
                MediaFile.id == published_id,
                MediaFile.episode_id == episode.episode_id,
            )
        )
    ).scalar_one_or_none()
    return belongs_to_episode or episode.media_file_id


async def _warm_emby(
    settings: Settings,
    episode: NextEpisode,
    *,
    transport=None,
) -> bool:
    if not settings.emby_url or not settings.emby_api_key:
        return True
    if not episode.logical_path:
        return False

    base_url = settings.emby_url.rstrip("/")
    expected_rel = (
        "STRM/" + episode.logical_path.replace("\\", "/").split("/STRM/", 1)[1]
        if "/STRM/" in episode.logical_path.replace("\\", "/")
        else episode.logical_path.replace("\\", "/").lstrip("/")
    )
    expected_path = f"/media/{expected_rel.lstrip('/')}"
    headers = {
        "X-Emby-Token": settings.emby_api_key,
        "Accept": "application/json",
    }

    def _matches_path(row_path: str | None) -> bool:
        value = str(row_path or "").replace("\\", "/")
        if value == expected_path:
            return True
        if "/STRM/" in value:
            return "STRM/" + value.split("/STRM/", 1)[1] == expected_rel
        return value.lstrip("/") == expected_rel

    async with httpx.AsyncClient(timeout=60, transport=transport) as client:
        users_response = await client.get(f"{base_url}/Users", headers=headers)
        users_response.raise_for_status()
        users = users_response.json()
        if not users:
            return False

        items_response = await client.get(
            f"{base_url}/Items",
            headers=headers,
            params={
                "Recursive": "true",
                "IncludeItemTypes": "Episode",
                "SearchTerm": episode.title,
                "Fields": "Path,MediaStreams",
                "Limit": 200,
            },
        )
        items_response.raise_for_status()
        item = next(
            (
                row
                for row in (items_response.json().get("Items") or [])
                if _matches_path(row.get("Path"))
            ),
            None,
        )
        if item is None:
            # Emby's Episode SearchTerm matches episode names rather than the show title.
            series_response = await client.get(
                f"{base_url}/Items",
                headers=headers,
                params={
                    "Recursive": "true",
                    "IncludeItemTypes": "Series",
                    "SearchTerm": episode.title,
                    "Fields": "Path",
                    "Limit": 50,
                },
            )
            series_response.raise_for_status()
            for series in series_response.json().get("Items") or []:
                series_id = series.get("Id")
                if not series_id:
                    continue
                ep_response = await client.get(
                    f"{base_url}/Items",
                    headers=headers,
                    params={
                        "ParentId": str(series_id),
                        "Recursive": "true",
                        "IncludeItemTypes": "Episode",
                        "Fields": "Path,MediaStreams",
                        "Limit": 2000,
                    },
                )
                ep_response.raise_for_status()
                item = next(
                    (
                        row
                        for row in (ep_response.json().get("Items") or [])
                        if _matches_path(row.get("Path"))
                    ),
                    None,
                )
                if item is not None:
                    break
        if item is None:
            logger.warning(
                "Next episode is not available in Emby media_file_id=%s path=%s",
                episode.media_file_id,
                expected_path,
            )
            return False
        if item.get("MediaStreams"):
            return True

        playback_response = await client.get(
            f"{base_url}/Items/{item['Id']}/PlaybackInfo",
            headers=headers,
            params={"UserId": users[0]["Id"]},
        )
        playback_response.raise_for_status()
        media_sources = playback_response.json().get("MediaSources") or []
        return bool(media_sources and media_sources[0].get("MediaStreams"))


async def prewarm_next_episode(
    media_file_id: str,
    *,
    session: AsyncSession | None = None,
    redis=None,
    settings: Settings | None = None,
    emby_transport=None,
) -> bool:
    owns_session = session is None
    if session is None:
        session = get_session_factory()()

    redis_client = redis
    try:
        if settings is None:
            settings = await get_effective_settings(session)
        episode = await find_next_episode(session, media_file_id)
        if episode is None:
            return True
        episode.media_file_id = await _published_media_file_id(
            session,
            settings,
            episode,
        )

        await session.commit()
        if redis_client is None and settings.app_env not in {"test", "development"}:
            from internal.common.redis import get_redis_client
            redis_client = await get_redis_client()

        service = TransferService(session, redis=redis_client, settings=settings)
        copy, _, error = await service.ensure_transferred(
            episode.media_file_id,
            wait=True,
            verify_existing=True,
        )
        await session.commit()
        if copy is None:
            logger.warning(
                "Next episode transfer prewarm failed media_file_id=%s error=%s",
                episode.media_file_id,
                error,
            )
            return False

        _suppress_scheduling.add(episode.media_file_id)
        now_probe = monotonic()
        _prune_prewarm_state(now_probe)
        _probe_notify_suppress_until[episode.media_file_id] = (
            now_probe + _PREWARM_NOTIFY_SUPPRESS_SECONDS
        )
        try:
            emby_ready = await _warm_emby(
                settings,
                episode,
                transport=emby_transport,
            )
        finally:
            _suppress_scheduling.discard(episode.media_file_id)
            now_done = monotonic()
            _prune_prewarm_state(now_done)
            _probe_notify_suppress_until[episode.media_file_id] = (
                now_done + _PREWARM_NOTIFY_SUPPRESS_SECONDS
            )
        if not emby_ready:
            return False

        try:
            await refresh_passive_health(
                session,
                settings,
                episode.media_file_id,
                emby_transport=emby_transport,
            )
            await session.commit()
        except Exception:  # noqa: BLE001
            # Health classification is advisory and must never turn a
            # successful prewarm into a playback failure.
            await session.rollback()
            logger.exception(
                "Passive media health check failed media_file_id=%s",
                episode.media_file_id,
            )

        logger.info(
            "Next episode prewarm completed current_media_file_id=%s "
            "next_media_file_id=%s episode=S%02dE%02d",
            media_file_id,
            episode.media_file_id,
            episode.season_number,
            episode.episode_number,
        )
        return True
    except Exception:  # noqa: BLE001
        await session.rollback()
        logger.exception(
            "Next episode prewarm failed current_media_file_id=%s",
            media_file_id,
        )
        return False
    finally:
        if owns_session:
            await session.close()


async def _delayed_prewarm(media_file_id: str) -> bool:
    async with asyncio.timeout(_PREWARM_TIMEOUT_SECONDS):
        await asyncio.sleep(10)
        return await prewarm_next_episode(media_file_id)


def schedule_next_episode_prewarm(media_file_id: str) -> None:
    now = monotonic()
    _prune_prewarm_state(now)
    if (
        media_file_id in _scheduled
        or bool(_suppress_scheduling)
        or len(_tasks) >= _MAX_PREWARM_TASKS
    ):
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    _scheduled.add(media_file_id)
    task = asyncio.create_task(_delayed_prewarm(media_file_id))
    _tasks.add(task)

    def done(completed: asyncio.Task) -> None:
        _tasks.discard(completed)
        try:
            if completed.result():
                _completed_until[media_file_id] = monotonic() + _PREWARM_COOLDOWN_SECONDS
            else:
                _scheduled.discard(media_file_id)
        except asyncio.CancelledError:
            _scheduled.discard(media_file_id)
        except Exception:  # noqa: BLE001
            _scheduled.discard(media_file_id)
            logger.exception(
                "Next episode prewarm task crashed current_media_file_id=%s",
                media_file_id,
            )

    task.add_done_callback(done)


async def shutdown_prewarm_tasks() -> None:
    """Cancel and join application-owned tasks before closing shared clients."""
    tasks = list(_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _tasks.clear()
    _scheduled.clear()
    _completed_until.clear()
    _suppress_scheduling.clear()
    _probe_notify_suppress_until.clear()
