"""Safe, metadata-only planning and execution for historical catalog rows."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from internal.catalog.coordination import catalog_transaction
from internal.config.settings import Settings
from internal.db.models import MediaCredit, MediaEpisode, MediaFile, MediaItem, MediaType
from internal.discovery.tmdb import (
    TMDBClient,
    apply_tmdb_details,
    hydrate_tmdb_metadata,
    tmdb_media_type,
)
from internal.emby.client import EmbyClient
from internal.generator.publication import publication_io, publication_lease
from internal.metadata.nfo import (
    CreditView,
    EpisodeView,
    NfoUpdate,
    plan_nfo_update,
    render_episode_nfo,
    render_item_nfo,
    write_nfo_update,
)


@dataclass(frozen=True)
class BackfillSelector:
    media_item_ids: tuple[str, ...] = ()
    tmdb_ids: tuple[str, ...] = ()
    media_type: MediaType | None = None
    all_items: bool = False

    def validate(self) -> None:
        has_ids = bool(self.media_item_ids or self.tmdb_ids)
        if not (self.all_items or has_ids or self.media_type):
            raise ValueError("必须指定筛选条件或显式使用 --all")
        if self.all_items and (has_ids or self.media_type):
            raise ValueError("--all 不能与其他筛选条件同时使用")
        if self.media_item_ids and self.tmdb_ids:
            raise ValueError("media_item_id 与 TMDB ID 不能混用")


@dataclass
class BackfillSummary:
    dry_run: bool
    selected: int = 0
    fetched: int = 0
    db_changed: int = 0
    nfo_created: int = 0
    nfo_updated: int = 0
    nfo_unchanged: int = 0
    nfo_skipped: int = 0
    failed: int = 0
    emby_refreshed: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _credit_views_from_details(details: dict, *, episode: bool = False) -> list[CreditView]:
    credits = details if episode else details.get("credits") or {}
    cast_key = "guest_stars" if episode else "cast"
    cast_type = "guest" if episode else "cast"
    rows: list[tuple[dict, str, str | None, int]] = [
        (raw, cast_type, str(raw.get("character") or "").strip() or None, index)
        for index, raw in enumerate(credits.get(cast_key) or [])
    ]
    for index, raw in enumerate(credits.get("crew") or []):
        job = str(raw.get("job") or "")
        if job == "Director":
            rows.append((raw, "director", None, index))
        elif raw.get("department") == "Writing" or job in {
            "Writer",
            "Screenplay",
            "Teleplay",
            "Story",
        }:
            rows.append((raw, "writer", job or None, index))
    if not episode:
        rows.extend(
            (raw, "creator", None, index)
            for index, raw in enumerate(details.get("created_by") or [])
        )
    result: list[CreditView] = []
    seen: set[tuple[str, str, str | None]] = set()
    for raw, credit_type, role_name, order in rows:
        person_id = str(raw.get("id") or "").strip()
        name = str(raw.get("name") or "").strip()
        key = (person_id, credit_type, role_name)
        if not person_id or not name or key in seen:
            continue
        seen.add(key)
        result.append(
            CreditView(
                person_id=person_id,
                name=name,
                original_name=str(raw.get("original_name") or "").strip() or None,
                profile_path=str(raw.get("profile_path") or "").strip() or None,
                credit_type=credit_type,
                role_name=role_name,
                display_order=order,
            )
        )
    return result


def _credit_views(credits: list[MediaCredit]) -> list[CreditView]:
    return [
        CreditView(
            person_id=row.person_id,
            name=row.person.name,
            original_name=row.person.original_name,
            profile_path=row.person.profile_path,
            credit_type=row.credit_type,
            role_name=row.role_name,
            display_order=row.display_order,
        )
        for row in credits
    ]


def _credit_signature_sort_key(row: tuple[object, ...]) -> tuple[str, ...]:
    """Sort credit signatures without comparing optional fields directly."""
    return tuple("" if value is None else str(value) for value in row)


def _safe_logical_path(root: Path, value: str | None) -> Path | None:
    if not value:
        return None
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        return None
    if relative.parts[0] != "STRM":
        return None
    target = root / relative
    parent = target.parent.resolve()
    if not parent.is_relative_to(root.resolve()) or not parent.is_dir():
        return None
    return target


def _preview_item(item: MediaItem, details: dict) -> MediaItem:
    preview = MediaItem(
        id=item.id,
        media_type=item.media_type,
        title=item.title,
        original_title=item.original_title,
        year=item.year,
        overview=item.overview,
        poster_path=item.poster_path,
        backdrop_path=item.backdrop_path,
        tmdb_id=item.tmdb_id,
        status=item.status,
        demo_data=item.demo_data,
        extra_meta=item.extra_meta,
    )
    apply_tmdb_details(preview, details)
    return preview


def _episode_view(episode: MediaEpisode, details: dict | None = None) -> EpisodeView:
    raw = details or {}
    still_path = raw.get("still_path") if details is not None else episode.still_path
    return EpisodeView(
        id=episode.id,
        season_number=episode.season_number,
        episode_number=episode.episode_number,
        title=(raw.get("name") or episode.title),
        overview=(raw.get("overview") or episode.overview),
        air_date=(raw.get("air_date") if details is not None else episode.air_date),
        runtime_minutes=(
            int(raw.get("runtime") or 0) or None
            if details is not None
            else episode.runtime_minutes
        ),
        rating=(
            float(raw["vote_average"])
            if details is not None and raw.get("vote_average") is not None
            else episode.rating
        ),
        vote_count=(
            int(raw["vote_count"])
            if details is not None and raw.get("vote_count") is not None
            else episode.vote_count
        ),
        still_path=str(still_path or "").strip() or None,
        tmdb_id=(
            str(raw.get("id"))
            if details is not None and raw.get("id") is not None
            else episode.tmdb_id
        ),
    )


def _plan_sidecars(
    root: Path,
    item: MediaItem,
    *,
    item_credits: list[CreditView],
    episode_details: dict[tuple[int, int], dict] | None = None,
    files: list[MediaFile] | None = None,
) -> tuple[list[NfoUpdate], int]:
    plans: dict[Path, NfoUpdate] = {}
    skipped = 0
    item_paths: set[Path] = set()
    for media_file in files if files is not None else item.files:
        strm_path = _safe_logical_path(root, media_file.logical_path)
        if strm_path is None:
            skipped += 1
            continue
        if item.media_type == MediaType.movie:
            item_path = strm_path.parent / "movie.nfo"
            refresh_path = str(strm_path.parent.relative_to(root))
        else:
            if len(strm_path.parents) < 2:
                skipped += 1
                continue
            item_path = strm_path.parent.parent / "tvshow.nfo"
            refresh_path = str(item_path.parent.relative_to(root))
        item_paths.add(item_path)
        plans[item_path] = plan_nfo_update(
            item_path,
            render_item_nfo(item, item_credits, item_path.parent),
            refresh_path,
        )
        if item.media_type == MediaType.movie or media_file.episode is None:
            continue
        raw = (episode_details or {}).get(
            (media_file.episode.season_number, media_file.episode.episode_number)
        )
        episode_path = strm_path.with_suffix(".nfo")
        episode_credits = (
            _credit_views_from_details(raw, episode=True)
            if raw is not None
            else _credit_views(list(media_file.episode.credits))
        )
        plans[episode_path] = plan_nfo_update(
            episode_path,
            render_episode_nfo(
                item,
                _episode_view(media_file.episode, raw),
                episode_credits,
                episode_path,
            ),
            refresh_path,
        )
    if not item_paths:
        skipped += 1
    return list(plans.values()), skipped


def _metadata_signature(item: MediaItem) -> str:
    payload = {
        "item": [
            item.title,
            item.original_title,
            item.year,
            item.overview,
            item.tagline,
            str(item.premiere_date or ""),
            item.genres,
            item.countries,
            item.studios,
            item.rating,
            item.vote_count,
            item.runtime_minutes,
            item.certification,
            item.original_language,
            item.external_ids,
            item.poster_path,
            item.backdrop_path,
            item.extra_meta,
        ],
        "credits": sorted(
            [
                (
                    row.person_id,
                    row.credit_type,
                    row.role_name,
                    row.display_order,
                    row.person.name,
                    row.person.original_name,
                    row.person.profile_path,
                )
                for row in item.credits
            ],
            key=_credit_signature_sort_key,
        ),
        "episodes": sorted(
            [
                (
                    episode.season_number,
                    episode.episode_number,
                    episode.title,
                    episode.overview,
                    str(episode.air_date or ""),
                    episode.runtime_minutes,
                    episode.rating,
                    episode.vote_count,
                    episode.still_path,
                    episode.tmdb_id,
                    sorted(
                        [
                            (
                                row.person_id,
                                row.credit_type,
                                row.role_name,
                                row.display_order,
                                row.person.name,
                            )
                            for row in episode.credits
                        ],
                        key=_credit_signature_sort_key,
                    ),
                )
                for episode in item.episodes
            ],
            key=_credit_signature_sort_key,
        ),
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def _load_options():
    return (
        selectinload(MediaItem.files)
        .selectinload(MediaFile.episode)
        .selectinload(MediaEpisode.credits)
        .selectinload(MediaCredit.person),
        selectinload(MediaItem.credits).selectinload(MediaCredit.person),
        selectinload(MediaItem.episodes)
        .selectinload(MediaEpisode.credits)
        .selectinload(MediaCredit.person),
    )


async def _select_item_ids(session: AsyncSession, selector: BackfillSelector) -> list[str]:
    selector.validate()
    query = select(MediaItem.id).where(MediaItem.tmdb_id.is_not(None))
    if selector.media_item_ids:
        query = query.where(MediaItem.id.in_(selector.media_item_ids))
    elif selector.tmdb_ids:
        query = query.where(MediaItem.tmdb_id.in_(selector.tmdb_ids))
    if selector.media_type:
        query = query.where(MediaItem.media_type == selector.media_type)
    ids = list((await session.execute(query.order_by(MediaItem.id))).scalars())
    if not ids:
        raise ValueError("没有匹配到带 TMDB ID 的媒体条目")
    return ids


async def _load_item(session: AsyncSession, item_id: str) -> MediaItem:
    item = (
        await session.execute(
            select(MediaItem)
            .where(MediaItem.id == item_id)
            .options(*_load_options())
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    return item


async def _fetch_episode_details(
    client: TMDBClient,
    item: MediaItem,
) -> dict[tuple[int, int], dict]:
    if tmdb_media_type(item.media_type) != "tv" or not item.tmdb_id:
        return {}
    seasons = sorted({row.season_number for row in item.episodes if row.season_number > 0})
    result: dict[tuple[int, int], dict] = {}
    for season_number in seasons:
        season = await client.season_details(str(item.tmdb_id), season_number)
        for raw in season.get("episodes") or []:
            episode_number = int(raw.get("episode_number") or 0)
            if episode_number > 0:
                result[(season_number, episode_number)] = raw
    return result


async def run_backfill(
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    selector: BackfillSelector,
    *,
    apply: bool = False,
    client: TMDBClient | None = None,
    emby: EmbyClient | None = None,
) -> BackfillSummary:
    """Run a safe metadata-only backfill. Dry-run never mutates DB or files."""
    tmdb = client or TMDBClient(settings)
    if not tmdb.configured:
        raise ValueError("TMDB 凭据尚未配置")
    async with factory() as session:
        item_ids = await _select_item_ids(session, selector)
    summary = BackfillSummary(dry_run=not apply, selected=len(item_ids))
    refresh_paths: set[str] = set()
    root = Path(settings.media_library_path).expanduser().resolve()

    for item_id in item_ids:
        try:
            async with factory() as session:
                item = await _load_item(session, item_id)
                before = _metadata_signature(item)
                details = await tmdb.details(
                    tmdb_media_type(item.media_type), str(item.tmdb_id)
                )
                summary.fetched += 1
                if apply:
                    async with catalog_transaction(session):
                        item = await _load_item(session, item_id)
                        episode_errors = await hydrate_tmdb_metadata(
                            session, tmdb, item, details=details
                        )
                        if episode_errors:
                            summary.errors.extend(
                                f"{item.title}: {error}" for error in episode_errors
                            )
                        await session.flush()
                        item = await _load_item(session, item_id)
                        plans, skipped = _plan_sidecars(
                            root,
                            item,
                            item_credits=_credit_views(list(item.credits)),
                        )
                        if _metadata_signature(item) != before:
                            summary.db_changed += 1
                    async with publication_lease(settings):
                        for plan in plans:
                            if plan.state == "create":
                                summary.nfo_created += 1
                            elif plan.state == "update":
                                summary.nfo_updated += 1
                            else:
                                summary.nfo_unchanged += 1
                            if await publication_io(write_nfo_update, plan):
                                refresh_paths.add(plan.refresh_path)
                else:
                    preview = _preview_item(item, details)
                    episode_details = await _fetch_episode_details(tmdb, item)
                    plans, skipped = _plan_sidecars(
                        root,
                        preview,
                        item_credits=_credit_views_from_details(details),
                        episode_details=episode_details,
                        files=list(item.files),
                    )
                    if '"metadata_schema_version":2' not in (item.extra_meta or ""):
                        summary.db_changed += 1
                    for plan in plans:
                        if plan.state == "create":
                            summary.nfo_created += 1
                        elif plan.state == "update":
                            summary.nfo_updated += 1
                        else:
                            summary.nfo_unchanged += 1
                summary.nfo_skipped += skipped
        except Exception as exc:  # noqa: BLE001
            summary.failed += 1
            summary.errors.append(f"{item_id}: {exc}")

    if apply and refresh_paths:
        emby_client = emby or EmbyClient(settings)
        if emby is not None or emby_client.enabled:
            result = await emby_client.notify_media_updated(
                sorted(refresh_paths)
            )
            if result.get("ok"):
                summary.emby_refreshed = int(result.get("updated") or len(refresh_paths))
            else:
                summary.failed += 1
                summary.errors.append(str(result.get("message") or "Emby 刷新失败"))
    return summary
