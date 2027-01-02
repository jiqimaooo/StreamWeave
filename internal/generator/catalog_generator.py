"""Generate Emby-friendly media library (STRM / NFO / posters) from catalog."""

from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET
import os
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

from PIL import Image, ImageDraw, ImageFont
import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from internal.common.logging import get_logger
from internal.common.paths import (
    atomic_write_bytes,
    atomic_write_text,
    clean_media_title,
    clean_short_drama_title,
    ensure_within,
    episode_basename,
    explicit_release_year,
    media_type_root,
    movie_folder,
    movie_strm_name,
    sanitize_name,
    season_folder,
)
from internal.config.settings import Settings, get_settings
from internal.security.auth import create_scoped_play_token
from internal.generator.publication import publication_lease, publication_io
from internal.catalog.coordination import catalog_transaction
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    ItemStatus,
    MediaCredit,
    MediaEpisode,
    MediaFile,
    MediaItem,
    MediaType,
    SourceStatus,
)
from internal.failures.registry import FailureRegistry
from internal.incidents import record_incident, resolve_incident
from internal.discovery.tmdb import (
    TMDBClient,
    persist_existing_episode_metadata,
    tmdb_image_url,
)
from internal.metadata.nfo import (
    CreditView,
    EpisodeView,
    plan_nfo_update,
    render_episode_nfo,
    render_item_nfo,
    write_nfo_update,
)

logger = get_logger(__name__)
DOUBAN_HOT_MOVIE_ROOT = "豆瓣热门电影"
DOUBAN_HOT_TV_ROOT = "豆瓣热门剧集"
DOUBAN_HOT_VARIETY_ROOT = "豆瓣热门综艺"
DOUBAN_TOP250_ROOT = "豆瓣电影Top250"
NON_MEDIA_TITLE_RE = re.compile(
    r"(?:图书|电子书|书籍|教程|课程|考研|办公|插件|软件|安卓游戏|"
    r"带货|变现|项目实操|思维课|聊天课|装修避坑|健身|工作流|考证|"
    r"训练营|网课|视频课|学习资料|课程资料|Excel|道德经|思维模型|B\s*站爆款|"
    r"世界杯.*中场秀|YouTube视频音频下载器|电脑游戏|PC免安装|全DLC|"
    r"\.pdf\b|\bFLAC\b|\bWAV\b)",
    re.I,
)
KNOWN_REGIONS = {
    "中国",
    "美国",
    "日本",
    "韩国",
    "英国",
    "法国",
    "德国",
    "印度",
    "泰国",
    "加拿大",
    "澳大利亚",
    "西班牙",
    "意大利",
    "俄罗斯",
    "其他",
}
LOCAL_ARTWORK_RE = re.compile(
    r"^(?:poster|fanart|backdrop|logo|thumb|"
    r"season\d{1,2}-poster|.+-thumb)\.(?:jpe?g|png|webp)$",
    re.I,
)


class PublishPathConflict(RuntimeError):
    """Raised when a generated media directory already belongs to another item."""


def is_short_drama(item: MediaItem) -> bool:
    return False  # 短剧已禁用


def is_variety(item: MediaItem) -> bool:
    if item.media_type != MediaType.tv:
        return False
    try:
        metadata = json.loads(item.extra_meta or "{}")
    except (TypeError, ValueError):
        return False
    return isinstance(metadata, dict) and metadata.get("content_kind") == "variety"


def is_publishable_media(item: MediaItem) -> bool:
    """Only expose matched media with at least one verified playable source."""
    title = (item.title or "").strip()
    if not (title and title.lower() != "unknown" and not NON_MEDIA_TITLE_RE.search(title)):
        return False
    if item.status != ItemStatus.active or not item.tmdb_id:
        return False
    try:
        metadata = json.loads(item.extra_meta or "{}")
    except (TypeError, ValueError):
        metadata = {}
    if metadata.get("metadata_hydrated") is not True:
        return False
    if metadata.get("metadata_unavailable") is True:
        return False
    if metadata.get("publishable", True) is False:
        return False
    return any(
        media_file.status == ItemStatus.active
        and any(
            source.status == SourceStatus.available and source.share_file_id
            for source in media_file.sources
        )
        for media_file in item.files
    )


def media_region(item: MediaItem) -> str:
    try:
        metadata = json.loads(item.extra_meta or "{}")
    except (TypeError, ValueError):
        metadata = {}
    return sanitize_name(str(metadata.get("region") or "其他"))


def is_remote_artwork_url(value: str | None) -> bool:
    return bool(value and value.startswith(("http://", "https://")))


@dataclass
class GenerateResult:
    movies: int = 0
    shows: int = 0
    episodes: int = 0
    strm_files: int = 0
    nfo_files: int = 0
    images: int = 0
    artwork_items: int = 0
    artwork_failures: int = 0
    removed: int = 0
    errors: list[str] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)


class CatalogGenerator:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.session = session
        self.settings = settings or get_settings()
        self.transport = transport
        # Always resolve so relative_to() works after ensure_within()
        self.root = Path(self.settings.media_library_path).expanduser().resolve()
        self.strm_root = self.root / "STRM"
        self.link_root = self.root / ".strm-links"
        self.failures = FailureRegistry(self.settings)

    def _play_url(self, media_file_id: str) -> str:
        base = self.settings.public_api_base.rstrip("/")
        token = create_scoped_play_token(media_file_id, play_token=self.settings.play_token)
        return f"{base}/api/v1/play/{media_file_id}?token={token}"

    def _write_strm(self, path: Path, media_file_id: str) -> bool:
        content = self._play_url(media_file_id) + "\n"
        if not re.fullmatch(r"[A-Za-z0-9_-]+", media_file_id):
            raise ValueError(f"Unsafe media file id: {media_file_id}")
        canonical = self.link_root / f"{media_file_id}.strm"
        # Older runs could leave a canonical entry as a broken/self-referencing
        # symlink. Canonical entries must always be regular files.
        changed = False
        if canonical.is_symlink():
            canonical.unlink()
            changed = True
        try:
            canonical_is_current = (
                canonical.is_file()
                and canonical.read_text(encoding="utf-8") == content
            )
        except (OSError, UnicodeError):
            canonical_is_current = False
        if not canonical_is_current:
            atomic_write_text(canonical, content)
            changed = True

        path.parent.mkdir(parents=True, exist_ok=True)
        relative_target = os.path.relpath(canonical, start=path.parent)
        if path.is_symlink() and os.readlink(path) == relative_target:
            return changed
        if path.is_symlink() or path.exists():
            path.unlink()
        # Relative links remain valid when the library is bind-mounted into
        # OpenList or Emby under a different container path.
        path.symlink_to(relative_target)
        return True

    @staticmethod
    def _credit_views(credits: list[MediaCredit]) -> list[CreditView]:
        return [
            CreditView(
                person_id=credit.person_id,
                name=credit.person.name,
                original_name=credit.person.original_name,
                profile_path=credit.person.profile_path,
                credit_type=credit.credit_type,
                role_name=credit.role_name,
                display_order=credit.display_order,
            )
            for credit in credits
            if credit.person is not None
        ]

    @staticmethod
    def _persist_nfo_text(path: Path, content: str, relative_parent: str) -> bool:
        update_plan = plan_nfo_update(path, content, relative_parent)
        return write_nfo_update(update_plan)

    def _write_item_nfo(self, path: Path, item: MediaItem) -> bool:
        content = render_item_nfo(
            item,
            self._credit_views(list(item.credits)),
            path.parent,
        )
        return self._persist_nfo_text(path, content, str(path.parent.relative_to(self.root)))

    async def _write_item_nfo_async(self, path: Path, item: MediaItem) -> bool:
        content = render_item_nfo(
            item,
            self._credit_views(list(item.credits)),
            path.parent,
        )
        return await publication_io(
            self._persist_nfo_text,
            path,
            content,
            str(path.parent.relative_to(self.root)),
        )

    def _write_movie_nfo(self, path: Path, item: MediaItem) -> bool:
        return self._write_item_nfo(path, item)

    def _write_tvshow_nfo(self, path: Path, item: MediaItem) -> bool:
        return self._write_item_nfo(path, item)

    def _render_episode_nfo_text(
        self,
        path: Path,
        item: MediaItem,
        episode: MediaEpisode | None,
        season: int,
        ep_num: int,
    ) -> str:
        resolved = episode or MediaEpisode(
            id=f"{item.id}:{season}:{ep_num}",
            media_item_id=item.id,
            season_number=season,
            episode_number=ep_num,
        )
        view = EpisodeView(
            id=resolved.id,
            season_number=season,
            episode_number=ep_num,
            title=resolved.title,
            overview=resolved.overview,
            air_date=resolved.air_date,
            runtime_minutes=resolved.runtime_minutes,
            rating=resolved.rating,
            vote_count=resolved.vote_count,
            still_path=resolved.still_path,
            tmdb_id=resolved.tmdb_id,
        )
        credits = self._credit_views(list(resolved.credits)) if episode else []
        return render_episode_nfo(item, view, credits, path)

    def _write_episode_nfo(
        self,
        path: Path,
        item: MediaItem,
        episode: MediaEpisode | None,
        season: int,
        ep_num: int,
        metadata: dict | None = None,
    ) -> bool:
        del metadata
        content = self._render_episode_nfo_text(path, item, episode, season, ep_num)
        return self._persist_nfo_text(path, content, str(path.parent.parent.relative_to(self.root)))

    async def _write_episode_nfo_async(
        self,
        path: Path,
        item: MediaItem,
        episode: MediaEpisode | None,
        season: int,
        ep_num: int,
    ) -> bool:
        content = self._render_episode_nfo_text(path, item, episode, season, ep_num)
        return await publication_io(
            self._persist_nfo_text,
            path,
            content,
            str(path.parent.parent.relative_to(self.root)),
        )

    @staticmethod
    def _write_xml(path: Path, root: ET.Element) -> None:
        tree = ET.ElementTree(root)
        ET.indent(tree, space="  ")
        content = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        try:
            if path.is_file() and path.read_bytes() == content:
                return
        except OSError:
            pass
        atomic_write_bytes(path, content)

    @staticmethod
    def _local_artwork_name(folder: Path, stem: str) -> str | None:
        for extension in (".jpg", ".jpeg", ".png", ".webp"):
            candidate = folder / f"{stem}{extension}"
            if candidate.is_file():
                return candidate.name
        return None

    @staticmethod
    def _folder_name(item: MediaItem) -> str:
        name = movie_folder(item.title, item.year)
        try:
            metadata = json.loads(item.extra_meta or "{}")
        except (TypeError, ValueError):
            metadata = {}
        if metadata.get("separate_publication_directory") is True:
            return f"{name} [tmdb-{sanitize_name(str(item.tmdb_id))}-{sanitize_name(item.id[-8:])}]"
        return name

    @staticmethod
    def _category_root_name(item: MediaItem) -> str:
        return (
            "电影"
            if item.media_type == MediaType.movie
            else media_type_root(
                "variety"
                if is_variety(item)
                else ("short_drama" if is_short_drama(item) else item.media_type.value)
            )
        )

    def _artwork_folder(self, item: MediaItem) -> Path:
        root_name = self._category_root_name(item)
        parent = Path("STRM") / root_name
        anime_section = self._anime_section(item)
        parent /= anime_section or media_region(item)
        return ensure_within(
            self.root, parent / self._folder_name(item)
        )

    @staticmethod
    def _anime_section(item: MediaItem) -> str | None:
        if item.media_type != MediaType.anime:
            return None
        try:
            metadata = json.loads(item.extra_meta or "{}")
        except (TypeError, ValueError):
            return None
        if not metadata.get("anime_directory_v1"):
            return None
        section = str(metadata.get("anime_collection") or "")
        return section if section in {"新番", "经典"} else None

    @staticmethod
    def _set_artwork_cache_state(item: MediaItem, complete: bool) -> None:
        try:
            metadata = json.loads(item.extra_meta or "{}")
        except (TypeError, ValueError):
            metadata = {}
        if metadata.get("artwork_cached") is complete:
            return
        metadata["artwork_cached"] = complete
        item.extra_meta = json.dumps(
            metadata, ensure_ascii=False, separators=(",", ":")
        )

    def _placeholder_image(
        self,
        path: Path,
        title: str,
        *,
        width: int,
        height: int,
        subtitle: str = "DEMO",
        color: tuple[int, int, int] = (59, 130, 246),
    ) -> None:
        if path.exists() and path.stat().st_size > 0:
            return
        img = Image.new("RGB", (width, height), color=(30, 41, 59))
        draw = ImageDraw.Draw(img)
        # top bar
        draw.rectangle([0, 0, width, 8], fill=color)
        try:
            font = ImageFont.load_default()
        except Exception:  # noqa: BLE001
            font = None
        text = sanitize_name(title)[:40]
        draw.text((24, height // 2 - 20), text, fill=(248, 250, 252), font=font)
        draw.text((24, height // 2 + 10), subtitle, fill=(148, 163, 184), font=font)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp.jpg")
        img.save(tmp, format="JPEG", quality=85)
        tmp.replace(path)

    async def generate_all(
        self,
        *,
        include_inactive: bool = False,
        item_ids: set[str] | None = None,
        cleanup_hot: bool = False,
        fetch_episode_metadata: bool = True,
        preserve_item_ids: set[str] | None = None,
        preserve_artwork: bool = False,
        download_artwork: bool = True,
        progress_cb: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
    ) -> GenerateResult:
        async with catalog_transaction(self.session), publication_lease(self.settings):
            result = await self._generate_all(
                include_inactive=include_inactive, item_ids=item_ids,
                cleanup_hot=cleanup_hot, fetch_episode_metadata=fetch_episode_metadata,
                preserve_item_ids=preserve_item_ids,
                preserve_artwork=preserve_artwork,
                download_artwork=download_artwork,
                progress_cb=progress_cb,
            )
            return result

    async def _generate_all(
        self,
        *,
        include_inactive: bool = False,
        item_ids: set[str] | None = None,
        cleanup_hot: bool = False,
        fetch_episode_metadata: bool = True,
        preserve_item_ids: set[str] | None = None,
        preserve_artwork: bool = False,
        download_artwork: bool = True,
        progress_cb: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
    ) -> GenerateResult:
        self.root.mkdir(parents=True, exist_ok=True)
        self.link_root.mkdir(parents=True, exist_ok=True)
        for sub in (
            DOUBAN_HOT_TV_ROOT,
            DOUBAN_HOT_MOVIE_ROOT,
            DOUBAN_HOT_VARIETY_ROOT,
            "电影",
            "电视剧",
            "综艺",
            "短剧",
            "动漫",
            "纪录片",
        ):
            (self.strm_root / sub).mkdir(parents=True, exist_ok=True)

        result = GenerateResult()
        id_query = select(MediaItem.id).order_by(MediaItem.id)
        if not include_inactive and item_ids is None and not preserve_item_ids:
            id_query = id_query.where(MediaItem.status.in_([ItemStatus.active, ItemStatus.unmatched]))
        if item_ids is not None:
            if not item_ids:
                if cleanup_hot:
                    result.removed += await publication_io(self._remove_stale_hot_files, set())
                return result
            id_query = id_query.where(MediaItem.id.in_(item_ids))

        target_ids = list((await self.session.execute(id_query)).scalars().all())
        batch_size = 200
        multi_batch = item_ids is None and len(target_ids) > batch_size

        douban_hot_items = {
            item_id: rank
            for item_id, rank in (
                await self.session.execute(
                    select(
                        CatalogTarget.matched_media_item_id,
                        CatalogTarget.source_rank,
                    ).where(
                        CatalogTarget.source == "douban_hot",
                        CatalogTarget.status == CatalogTargetStatus.matched,
                        CatalogTarget.matched_media_item_id.is_not(None),
                        *(
                            [CatalogTarget.matched_media_item_id.in_(item_ids)]
                            if item_ids is not None
                            else []
                        ),
                    )
                )
            ).all()
        }
        douban_variety_items: dict[str, int] = {}
        variety_targets = (
            await self.session.execute(
                select(CatalogTarget).where(
                    CatalogTarget.collection_ranks.contains('"douban_variety":'),
                    CatalogTarget.status == CatalogTargetStatus.matched,
                    CatalogTarget.matched_media_item_id.is_not(None),
                )
            )
        ).scalars()
        for target in variety_targets:
            try:
                ranks = json.loads(target.collection_ranks or "{}")
                rank = int(ranks.get("douban_variety") or 0)
            except (TypeError, ValueError):
                continue
            if rank > 0 and target.matched_media_item_id:
                douban_variety_items[target.matched_media_item_id] = rank
        expected_dirs: set[Path] = set()
        expected_files: set[Path] = set()
        previous_logical_paths: dict[str, dict[str, str | None]] = {}
        cleanup_items: dict[str, SimpleNamespace] = {}
        unpublishable_item_ids: set[str] = set()
        expected_files_by_item: dict[str, set[Path]] = {}
        failed_item_ids: set[str] = set()
        failed_file_ids: set[str] = set()
        preserve_set = set(preserve_item_ids or set())
        if preserve_set:
            preserve_list = list(preserve_set)
            owners: set[str] = set()
            for start in range(0, len(preserve_list), 1000):
                owners.update(
                    (
                        await self.session.execute(
                            select(MediaFile.id).where(
                                MediaFile.media_item_id.in_(preserve_list[start : start + 1000])
                            )
                        )
                    ).scalars()
                )

            def _scan_preserved() -> tuple[set[Path], set[Path]]:
                kept_files: set[Path] = set()
                kept_dirs: set[Path] = set()
                if not self.strm_root.exists():
                    return kept_files, kept_dirs
                for path in self.strm_root.rglob("*.strm"):
                    if self._strm_media_file_id(path) not in owners:
                        continue
                    entry = self._published_entry_root(path)
                    if entry is not None:
                        kept_files.update(p for p in entry.rglob("*") if p.is_file() or p.is_symlink())
                        kept_dirs.update((entry, *entry.parents))
                return kept_files, kept_dirs

            preserved_files, preserved_dirs = await publication_io(_scan_preserved)
            expected_files.update(preserved_files)
            expected_dirs.update(preserved_dirs)

        def _snapshot_processed(item: MediaItem, *, publishable: bool) -> None:
            cleanup_items[item.id] = SimpleNamespace(
                id=item.id,
                category_root=self._category_root_name(item),
                folder_name=self._folder_name(item),
                files=[
                    SimpleNamespace(id=row.id, logical_path=row.logical_path)
                    for row in item.files
                ],
            )
            if not publishable:
                unpublishable_item_ids.add(item.id)

        work_ids = [mid for mid in target_ids if mid not in preserve_set]
        total_work = len(work_ids)
        processed_work = 0
        last_progress_emit = 0.0
        current_dir_label = ""

        async def _emit_gen_progress(force: bool = False, *, phase_note: str = "") -> None:
            nonlocal last_progress_emit
            if progress_cb is None:
                return
            now = time.monotonic()
            if not force and (now - last_progress_emit) < 0.4:
                return
            last_progress_emit = now
            res = progress_cb(
                {
                    "processed": processed_work,
                    "total": total_work,
                    "movies": result.movies,
                    "shows": result.shows,
                    "episodes": result.episodes,
                    "strm_files": result.strm_files,
                    "nfo_files": result.nfo_files,
                    "current_dir": phase_note or current_dir_label,
                }
            )
            if asyncio.iscoroutine(res):
                await res

        await _emit_gen_progress(force=True, phase_note="正在加载影视目录…")
        image_client = httpx.AsyncClient(
            timeout=20,
            follow_redirects=True,
            transport=self.transport,
        )
        try:
            for start in range(0, len(work_ids), batch_size):
                batch_ids = work_ids[start : start + batch_size]
                q = select(MediaItem).where(MediaItem.id.in_(batch_ids)).options(
                    selectinload(MediaItem.files)
                    .selectinload(MediaFile.episode)
                    .selectinload(MediaEpisode.credits)
                    .selectinload(MediaCredit.person),
                    selectinload(MediaItem.files).selectinload(MediaFile.sources),
                    selectinload(MediaItem.credits).selectinload(MediaCredit.person),
                    selectinload(MediaItem.episodes)
                    .selectinload(MediaEpisode.credits)
                    .selectinload(MediaCredit.person),
                ).execution_options(populate_existing=True)
                rows = (await self.session.execute(q)).scalars().all()
                for item in rows:
                    previous_logical_paths[item.id] = {
                        media_file.id: media_file.logical_path for media_file in item.files
                    }
                for item in rows:
                    await asyncio.sleep(0)
                    if item.media_type == MediaType.movie:
                        cleaned_year = explicit_release_year(item.title or "") or item.year
                        if item.year != cleaned_year:
                            item.year = cleaned_year
                        cleaned_title = clean_media_title(item.title or "", cleaned_year)
                    elif is_short_drama(item):
                        cleaned_title = clean_short_drama_title(item.title or "")
                    else:
                        cleaned_title = clean_media_title(item.title or "", item.year)
                    if item.title != cleaned_title:
                        item.title = cleaned_title
                    if not is_publishable_media(item):
                        _snapshot_processed(item, publishable=False)
                        expected_files_by_item[item.id] = set()
                        processed_work += 1
                        if processed_work % 25 == 0:
                            await _emit_gen_progress(force=False)
                        continue
                    current_dir_label = f"{self._category_root_name(item)}/{self._folder_name(item)}"
                    try:
                        if (
                            fetch_episode_metadata
                            and item.media_type
                            in {MediaType.tv, MediaType.anime, MediaType.documentary}
                            and item.tmdb_id
                            and '"episode_metadata_schema_version":2'
                            not in (item.extra_meta or "")
                        ):
                            tmdb = TMDBClient(self.settings, self.transport)
                            if tmdb.configured:
                                episode_errors = await persist_existing_episode_metadata(
                                    self.session, tmdb, item
                                )
                                result.errors.extend(
                                    f"{item.title}: {error}" for error in episode_errors
                                )
                                item = (
                                    await self.session.execute(
                                        select(MediaItem)
                                        .where(MediaItem.id == item.id)
                                        .options(
                                            selectinload(MediaItem.files)
                                            .selectinload(MediaFile.episode)
                                            .selectinload(MediaEpisode.credits)
                                            .selectinload(MediaCredit.person),
                                            selectinload(MediaItem.files).selectinload(
                                                MediaFile.sources
                                            ),
                                            selectinload(MediaItem.credits).selectinload(
                                                MediaCredit.person
                                            ),
                                            selectinload(MediaItem.episodes)
                                            .selectinload(MediaEpisode.credits)
                                            .selectinload(MediaCredit.person),
                                        )
                                        .execution_options(populate_existing=True)
                                    )
                                ).scalar_one()
                        cache_artwork = any(
                            is_remote_artwork_url(value)
                            for value in (item.poster_path, item.backdrop_path)
                        )
                        if item.media_type == MediaType.movie:
                            dirs, files = await self._generate_movie(
                                item,
                                result,
                                image_client,
                                cache_artwork,
                                download_artwork=download_artwork,
                            )
                            expected_dirs.update(dirs)
                            expected_files.update(files)
                            item_files = set(files)
                            if item.id in douban_hot_items:
                                hot_dirs, hot_files = await publication_io(self._mirror_hot_paths,
                                    files,
                                    self.strm_root / "电影",
                                    self.strm_root / DOUBAN_HOT_MOVIE_ROOT,
                                    douban_hot_items[item.id],
                                )
                                expected_dirs.update(hot_dirs)
                                expected_files.update(hot_files)
                                item_files.update(hot_files)
                            result.movies += 1
                        elif item.media_type in (
                            MediaType.tv,
                            MediaType.anime,
                            MediaType.documentary,
                        ):
                            episode_image_size = (
                                "original"
                                if (
                                    item.id in douban_hot_items
                                    or item.id in douban_variety_items
                                )
                                else "w780"
                            )
                            dirs, files = await self._generate_series(
                                item,
                                result,
                                image_client,
                                cache_artwork,
                                fetch_episode_metadata,
                                episode_image_size,
                                download_artwork=download_artwork,
                            )
                            expected_dirs.update(dirs)
                            expected_files.update(files)
                            item_files = set(files)
                            if (
                                item.id in douban_hot_items
                                and item.media_type == MediaType.tv
                                and not is_short_drama(item)
                                and not is_variety(item)
                            ):
                                hot_dirs, hot_files = await publication_io(self._mirror_hot_paths,
                                    files,
                                    self.strm_root / "电视剧",
                                    self.strm_root / DOUBAN_HOT_TV_ROOT,
                                    douban_hot_items[item.id],
                                )
                                expected_dirs.update(hot_dirs)
                                expected_files.update(hot_files)
                                item_files.update(hot_files)
                            if (
                                item.id in douban_variety_items
                                and is_variety(item)
                            ):
                                variety_dirs, variety_files = await publication_io(self._mirror_hot_paths,
                                    files,
                                    self.strm_root / "综艺",
                                    self.strm_root / DOUBAN_HOT_VARIETY_ROOT,
                                    douban_variety_items[item.id],
                                )
                                expected_dirs.update(variety_dirs)
                                expected_files.update(variety_files)
                                item_files.update(variety_files)
                            result.shows += 1
                        _snapshot_processed(item, publishable=True)
                        expected_files_by_item[item.id] = item_files
                        await publication_io(self.failures.resolve, "generate", f"media_item:{item.id}")
                        await resolve_incident(self.session, f"directory:{item.id}", reset_fingerprint=True)
                    except Exception as exc:  # noqa: BLE001
                        if isinstance(exc, PublishPathConflict):
                            has_existing_published = any(
                                bool(row.logical_path) for row in item.files
                            )
                            if has_existing_published:
                                failed_item_ids.add(item.id)
                                failed_file_ids.update(row.id for row in item.files)
                            else:
                                _snapshot_processed(item, publishable=True)
                                expected_files_by_item[item.id] = set()
                            await record_incident(
                                self.session, kind="directory", dedup_key=f"directory:{item.id}",
                                title=f"目录冲突：{item.title}", message=str(exc), fingerprint=str(exc),
                                context={"media_item_id": item.id}, action_path=f"/media?item={item.id}",
                            )
                        else:
                            failed_item_ids.add(item.id)
                            failed_file_ids.update(row.id for row in item.files)
                        logger.exception("Generate failed for %s", item.title)
                        result.errors.append(f"{item.title}: {exc}")
                        await publication_io(
                            self.failures.record,
                            "generate",
                            f"media_item:{item.id}",
                            item.title,
                            str(exc),
                            detail={"media_item_id": item.id},
                        )
                    processed_work += 1
                    if processed_work % 10 == 0:
                        await _emit_gen_progress(force=False)
                await self.session.flush()
                await _emit_gen_progress(force=False)
                if multi_batch:
                    # Release heavy selectinload graphs between batches so large libraries
                    # never stall the event loop or exhaust worker memory.
                    self.session.expire_all()
                await asyncio.sleep(0)
        finally:
            await image_client.aclose()

        await _emit_gen_progress(force=True, phase_note="正在清理过期媒体文件与目录…")

        # Filesystem traversal can take minutes on large libraries. Snapshot only
        # loaded scalars so the thread never accesses or mutates ORM instances.
        before_cleanup_paths = {
            row.id: row.logical_path
            for snapshot in cleanup_items.values()
            for row in snapshot.files
        }
        removed, changed_paths = await publication_io(
            self._remove_stale_item_files, cleanup_items,
            expected_files_by_item, previous_logical_paths,
            preserve_artwork=preserve_artwork,
        )
        for key, snapshot in cleanup_items.items():
            for row in snapshot.files:
                if row.logical_path != before_cleanup_paths.get(row.id):
                    await self.session.execute(
                        update(MediaFile)
                        .where(MediaFile.id == row.id)
                        .values(logical_path=row.logical_path)
                    )
            if key in unpublishable_item_ids:
                # Withdrawn media no longer competes for a publication directory.
                await publication_io(self.failures.resolve, "generate", f"media_item:{key}")
                await resolve_incident(self.session, f"directory:{key}", reset_fingerprint=True)
        result.removed += removed
        seen_result_paths = set(result.paths)
        for path in sorted(changed_paths):
            relative = str(path.relative_to(self.root))
            if relative not in seen_result_paths:
                seen_result_paths.add(relative)
                result.paths.append(relative)

        if cleanup_hot and not failed_item_ids:
            result.removed += await publication_io(self._remove_stale_hot_files, expected_files)
        elif item_ids is None:
            result.removed += await publication_io(
                self._remove_stale_published_files,
                expected_files,
                protected_file_ids=failed_file_ids,
            )
            # Remove orphaned active-looking folders only under known roots (safe cleanup)
            result.removed += await publication_io(
                self._cleanup_orphans,
                expected_dirs,
                preserve_artwork=preserve_artwork,
                protected_item_ids=failed_item_ids,
            )
            await publication_io(self._prune_empty_dirs)
        return result

    def _remove_stale_item_files(
        self,
        items: dict[str, MediaItem],
        expected_by_item: dict[str, set[Path]],
        previous_logical_paths: dict[str, dict[str, str | None]],
        *,
        preserve_artwork: bool = False,
    ) -> tuple[int, set[Path]]:
        """Remove only generated aliases and sidecars owned by processed items."""
        if not items or not self.strm_root.exists():
            return 0, set()

        canonical_owner: dict[Path, tuple[str, str]] = {}
        for item_id, item in items.items():
            for media_file in item.files:
                canonical_owner[self._canonical_strm_path(media_file.id)] = (
                    item_id,
                    media_file.id,
                )

        stale: dict[str, set[Path]] = {item_id: set() for item_id in items}
        root_owners: dict[tuple[str, Path], bool] = {}
        changed_paths: set[Path] = set()
        for item_id, old_paths in previous_logical_paths.items():
            if item_id not in items:
                continue
            expected = expected_by_item.get(item_id, set())
            for media_file_id, old_value in old_paths.items():
                if not old_value:
                    continue
                relative = Path(old_value)
                old_path = self.root / relative
                if (
                    relative.is_absolute()
                    or not old_path.parent.resolve().is_relative_to(self.root)
                    or old_path in expected
                ):
                    continue
                if self._strm_belongs_to(old_path, media_file_id):
                    stale[item_id].add(old_path)

        # Also detect obsolete duplicate directories for processed items across
        # sibling region/collection buckets (e.g. anime migrated from 动漫/日本
        # to 动漫/经典 when logical_path already pointed to the new location).
        for item_id, item in items.items():
            category_root = getattr(item, "category_root", None)
            folder_name = getattr(item, "folder_name", None)
            if not category_root or not folder_name:
                continue
            category_dir = self.strm_root / category_root
            if not category_dir.is_dir():
                continue
            expected = expected_by_item.get(item_id, set())
            expected_entry_roots = {
                root
                for path in expected
                if (root := self._published_entry_root(path)) is not None
            }
            buckets = list(KNOWN_REGIONS)
            if category_root == "动漫":
                buckets.extend(("新番", "经典"))
            candidates = [category_dir / bucket / folder_name for bucket in buckets]
            candidates.append(category_dir / folder_name)
            for candidate in candidates:
                if candidate in expected_entry_roots or not candidate.is_dir():
                    continue
                if not self._entry_nfo_belongs_to(candidate, item_id):
                    continue
                root_owners[(item_id, candidate)] = True
                changed_paths.add(candidate)
                for path in candidate.rglob("*.strm"):
                    file_id = self._strm_media_file_id(path)
                    if file_id is not None and path not in expected:
                        stale[item_id].add(path)

        for hot_name in (
            DOUBAN_HOT_TV_ROOT,
            DOUBAN_HOT_MOVIE_ROOT,
            DOUBAN_HOT_VARIETY_ROOT,
            DOUBAN_TOP250_ROOT,
        ):
            hot_root = self.strm_root / hot_name
            if not hot_root.exists():
                continue
            for path in hot_root.rglob("*.strm"):
                owner = (
                    canonical_owner.get(self._symlink_target_path(path))
                    if path.is_symlink()
                    else None
                )
                if owner and path not in expected_by_item.get(owner[0], set()):
                    stale[owner[0]].add(path)

        for item_id, paths in stale.items():
            for path in paths:
                entry_root = self._published_entry_root(path)
                if entry_root is not None:
                    key = (item_id, entry_root)
                    if key not in root_owners:
                        root_owners[key] = self._entry_nfo_belongs_to(
                            entry_root, item_id
                        )
                    changed_paths.add(entry_root)
                else:
                    changed_paths.add(path.parent)

        removed = 0
        for item_id, paths in stale.items():
            # When an item relocated to a new directory (expected is non-empty),
            # clean generated episode thumbs in the old location so Emby does not
            # keep a 0-episode duplicate shell alongside the new directory.
            keep_artwork = preserve_artwork and not bool(expected_by_item.get(item_id))
            for path in paths:
                for generated in (
                    path,
                    path.with_suffix(".nfo"),
                    path.with_name(f"{path.stem}-thumb.jpg"),
                ):
                    if keep_artwork and generated.suffix.lower() not in {".strm", ".nfo"}:
                        continue
                    if generated.is_file() or generated.is_symlink():
                        generated.unlink(missing_ok=True)
                        removed += 1

        category_roots = {
            self.strm_root / name
            for name in (
                DOUBAN_HOT_TV_ROOT,
                DOUBAN_HOT_MOVIE_ROOT,
                DOUBAN_HOT_VARIETY_ROOT,
                "电影",
                "电视剧",
                "综艺",
                "短剧",
                "动漫",
                "纪录片",
            )
        }
        for (item_id, entry_root), owned in root_owners.items():
            if not owned or any(entry_root.rglob("*.strm")):
                continue
            expected = expected_by_item.get(item_id, set())
            if any(path == entry_root or entry_root in path.parents for path in expected):
                continue
            keep_artwork = preserve_artwork and not bool(expected)
            generated_files = (
                candidate
                for candidate in entry_root.rglob("*")
                if candidate.is_file() or candidate.is_symlink()
            )
            for path in sorted(
                generated_files,
                key=lambda candidate: len(candidate.parts),
                reverse=True,
            ):
                if (
                    path.suffix.lower() == ".nfo"
                    or path.is_symlink()
                    or (not keep_artwork and LOCAL_ARTWORK_RE.fullmatch(path.name))
                ):
                    path.unlink(missing_ok=True)
                    removed += 1
            for directory in sorted(
                (candidate for candidate in entry_root.rglob("*") if candidate.is_dir()),
                key=lambda candidate: len(candidate.parts),
                reverse=True,
            ):
                try:
                    directory.rmdir()
                except OSError:
                    pass
            try:
                entry_root.rmdir()
            except OSError:
                pass
            # Also prune empty region/collection bucket parent if nothing remains inside.
            parent_bucket = entry_root.parent
            if parent_bucket not in category_roots and parent_bucket != self.strm_root:
                try:
                    parent_bucket.rmdir()
                except OSError:
                    pass

        link_root_resolved = self.link_root.resolve()
        for item_id, item in items.items():
            expected = expected_by_item.get(item_id, set())
            published_canonical_targets = {
                self._symlink_target_path(path)
                for path in expected
                if path.suffix.lower() == ".strm" and path.is_symlink()
            }
            for media_file in item.files:
                canonical = self.link_root / f"{media_file.id}.strm"
                canonical_resolved = link_root_resolved / f"{media_file.id}.strm"
                has_published_alias = canonical_resolved in published_canonical_targets
                if not has_published_alias and (
                    canonical.is_file() or canonical.is_symlink()
                ):
                    canonical.unlink(missing_ok=True)
                    removed += 1
                if not media_file.logical_path:
                    continue
                relative = Path(media_file.logical_path)
                logical_path = self.root / relative
                if (
                    relative.is_absolute()
                    or not logical_path.parent.resolve().is_relative_to(self.root)
                ):
                    media_file.logical_path = None
                    continue
                if logical_path not in expected:
                    media_file.logical_path = None

        return removed, changed_paths

    def _strm_belongs_to(self, path: Path, media_file_id: str) -> bool:
        return self._strm_media_file_id(path) == media_file_id

    def _strm_media_file_id(self, path: Path) -> str | None:
        if path.is_symlink():
            target = self._symlink_target_path(path)
            if target.parent == self.link_root.resolve() and re.fullmatch(
                r"[A-Za-z0-9_-]+\.strm", target.name
            ):
                return target.stem
            return None
        if not path.is_file() or path.stat().st_size > 16 * 1024:
            return None
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return None
        match = re.search(r"/api/v1/play/([A-Za-z0-9_-]+)", content)
        return match.group(1) if match else None

    def _canonical_strm_path(self, media_file_id: str) -> Path:
        return self.link_root.resolve() / f"{media_file_id}.strm"

    @staticmethod
    def _symlink_target_path(path: Path) -> Path:
        target = Path(os.readlink(path))
        if not target.is_absolute():
            target = path.parent / target
        return target.parent.resolve() / target.name

    @staticmethod
    def _identity_snapshot(item: MediaItem):
        return SimpleNamespace(id=item.id, title=item.title, year=item.year,
                               tmdb_id=item.tmdb_id,
                               files=[SimpleNamespace(id=row.id) for row in item.files])

    def _ensure_entry_available(self, entry_root: Path, item: MediaItem) -> None:
        if not entry_root.exists():
            return
        owner = self._entry_streamweave_id(entry_root)
        if owner and owner != item.id:
            raise PublishPathConflict(
                f"发布目录已属于其他媒体条目: {entry_root.relative_to(self.root)}"
            )
        for name in ("movie.nfo", "tvshow.nfo"):
            nfo = entry_root / name
            if not nfo.is_file():
                continue
            try:
                if nfo.stat().st_size > 1024 * 1024:
                    raise ValueError("NFO exceeds size limit")
                metadata = ET.fromstring(nfo.read_bytes())
            except (OSError, ET.ParseError, ValueError) as exc:
                raise PublishPathConflict(f"发布目录的 NFO 无法验证: {entry_root.relative_to(self.root)}") from exc
            tmdb_id = metadata.findtext("uniqueid[@type='tmdb']") or metadata.findtext("tmdbid")
            title = metadata.findtext("title")
            if (owner != item.id and tmdb_id and str(tmdb_id) != str(item.tmdb_id)) or (
                not owner and not tmdb_id and title
                and clean_media_title(title, item.year) != clean_media_title(item.title, item.year)
            ):
                raise PublishPathConflict(f"发布目录 NFO 属于其他媒体身份: {entry_root.relative_to(self.root)}")
        media_file_ids = {media_file.id for media_file in item.files}
        foreign_strm = any(
            self._strm_media_file_id(path) not in media_file_ids
            for path in entry_root.rglob("*.strm")
        )
        if foreign_strm:
            raise PublishPathConflict(
                f"发布目录包含其他媒体文件: {entry_root.relative_to(self.root)}"
            )

    def _published_entry_root(self, path: Path) -> Path | None:
        try:
            relative = path.relative_to(self.strm_root)
        except ValueError:
            return None
        parts = relative.parts
        if len(parts) < 3:
            return None
        category = parts[0]
        if category in {
            DOUBAN_HOT_TV_ROOT,
            DOUBAN_HOT_MOVIE_ROOT,
            DOUBAN_HOT_VARIETY_ROOT,
            DOUBAN_TOP250_ROOT,
        }:
            return self.strm_root / category / parts[1]
        if category not in {"电影", "电视剧", "综艺", "短剧", "动漫", "纪录片"}:
            return None
        if parts[1] in KNOWN_REGIONS or (
            category == "动漫" and parts[1] in {"新番", "经典"}
        ):
            if len(parts) < 4:
                return None
            return self.strm_root / category / parts[1] / parts[2]
        return self.strm_root / category / parts[1]

    @staticmethod
    def _entry_nfo_belongs_to(entry_root: Path, item_id: str) -> bool:
        return CatalogGenerator._entry_streamweave_id(entry_root) == item_id

    @staticmethod
    def _entry_streamweave_id(entry_root: Path) -> str | None:
        for name in ("movie.nfo", "tvshow.nfo"):
            nfo = entry_root / name
            if not (nfo.is_file() or nfo.is_symlink()):
                continue
            try:
                root = ET.parse(nfo).getroot()
            except (ET.ParseError, OSError):
                continue
            for node in root.findall("uniqueid"):
                if node.get("type") == "streamweave" and (node.text or "").strip():
                    return (node.text or "").strip()
        return None

    def _remove_stale_hot_files(self, expected: set[Path]) -> int:
        """Remove obsolete aliases only from the generated hot-list roots."""
        removed = 0
        for name in (
            DOUBAN_HOT_TV_ROOT,
            DOUBAN_HOT_MOVIE_ROOT,
            DOUBAN_HOT_VARIETY_ROOT,
            DOUBAN_TOP250_ROOT,
        ):
            root = self.strm_root / name
            if not root.exists():
                continue
            for path in root.rglob("*"):
                if (path.is_file() or path.is_symlink()) and path not in expected:
                    path.unlink(missing_ok=True)
                    removed += 1
            for path in sorted(
                (entry for entry in root.rglob("*") if entry.is_dir()),
                key=lambda entry: len(entry.parts),
                reverse=True,
            ):
                try:
                    path.rmdir()
                except OSError:
                    pass
        return removed

    @staticmethod
    def _render_ranked_nfo(
        source: Path,
        rank: int,
        *,
        title_prefix: str | None = None,
    ) -> str | None:
        try:
            raw = source.read_text(encoding="utf-8")
            root = ET.fromstring(raw)
        except (OSError, ET.ParseError):
            return None
        if title_prefix:
            title_node = root.find("title")
            if title_node is not None:
                orig_title = (title_node.text or "").strip()
                if orig_title and not orig_title.startswith(title_prefix):
                    title_node.text = f"{title_prefix}{orig_title}"
        sort_value = f"Top {rank:03d}" if title_prefix else f"{rank:03d}"
        sort_node = root.find("sorttitle")
        if sort_node is None:
            sort_node = ET.Element("sorttitle")
            title_node = root.find("title")
            if title_node is not None:
                idx = list(root).index(title_node) + 1
                root.insert(idx, sort_node)
            else:
                root.insert(0, sort_node)
        sort_node.text = sort_value
        ET.indent(root, space="  ")
        return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(
            root, encoding="unicode"
        )

    def _mirror_hot_paths(
        self,
        paths: list[Path],
        source_root: Path,
        hot_root: Path,
        rank: int | None,
        *,
        prefix_strm: str | None = None,
        title_prefix: str | None = None,
    ) -> tuple[set[Path], set[Path]]:
        """Publish the current Douban chart as links without copying media."""
        directories: set[Path] = {hot_root}
        files: set[Path] = set()
        for source in paths:
            relative = source.relative_to(source_root)
            if len(relative.parts) > 1 and relative.parts[0] in KNOWN_REGIONS:
                relative = Path(*relative.parts[1:])
            if rank and relative.parts:
                relative = Path(
                    f"{rank:03d}. {relative.parts[0]}",
                    *relative.parts[1:],
                )
            if prefix_strm and source.suffix.lower() == ".strm":
                relative = relative.with_name(f"{prefix_strm}{relative.name}")
            # Validate the parent without resolving the final alias itself.
            # Resolving an existing symlink here would turn ``alias`` into its
            # regular-library target and the parent walk below would never
            # reach ``hot_root``.
            alias_path = hot_root / relative
            alias_parent = alias_path.parent.resolve()
            hot_root_resolved = hot_root.resolve()
            if not alias_parent.is_relative_to(hot_root_resolved):
                raise ValueError(f"Hot alias escapes hot root: {alias_path}")
            alias = alias_parent / alias_path.name
            alias.parent.mkdir(parents=True, exist_ok=True)
            if (
                rank
                and source.name in {"movie.nfo", "tvshow.nfo"}
                and source.is_file()
            ):
                rendered = self._render_ranked_nfo(
                    source, rank, title_prefix=title_prefix
                )
                if rendered is not None:
                    if alias.is_symlink():
                        alias.unlink()
                    try:
                        current_text = alias.read_text(encoding="utf-8") if alias.is_file() else None
                    except OSError:
                        current_text = None
                    if current_text != rendered:
                        atomic_write_text(alias, rendered)
                    files.add(alias)
                    parent = alias.parent
                    while True:
                        directories.add(parent)
                        if parent == hot_root_resolved:
                            break
                        parent = parent.parent
                    continue
            relative_target = os.path.relpath(source.resolve(), start=alias.parent)
            if not (alias.is_symlink() and os.readlink(alias) == relative_target):
                if alias.is_symlink() or alias.exists():
                    alias.unlink()
                alias.symlink_to(relative_target)
            files.add(alias)
            parent = alias.parent
            while True:
                directories.add(parent)
                if parent == hot_root_resolved:
                    break
                parent = parent.parent
        return directories, files

    async def _generate_movie(
        self,
        item: MediaItem,
        result: GenerateResult,
        image_client: httpx.AsyncClient,
        cache_artwork: bool,
        *,
        download_artwork: bool = True,
    ) -> tuple[list[Path], list[Path]]:
        folder_name = self._folder_name(item)
        region_dir = ensure_within(
            self.root, Path("STRM") / "电影" / media_region(item)
        )
        folder = ensure_within(self.root, region_dir.relative_to(self.root) / folder_name)
        await publication_io(self._ensure_entry_available, folder, self._identity_snapshot(item))
        await publication_io(folder.mkdir, parents=True, exist_ok=True)

        active_files = [
            f
            for f in item.files
            if f.status == ItemStatus.active
            and any(
                source.status == SourceStatus.available and source.share_file_id
                for source in f.sources
            )
        ]
        if not active_files:
            return [region_dir, folder], []

        # Deterministic primary selection so multi-file movies never flap across heap order.
        from internal.discovery.media_quality import video_quality_rank
        active_files.sort(
            key=lambda f: (
                video_quality_rank({"file_name": f.filename, "size": f.file_size}),
                bool(f.logical_path),
                f.id,
            ),
            reverse=True,
        )
        primary = active_files[0]
        strm_path = folder / movie_strm_name(item.title, item.year)
        changed = await publication_io(self._write_strm, strm_path, primary.id)
        result.strm_files += 1
        logical_path = str(strm_path.relative_to(self.root))
        if primary.logical_path != logical_path:
            primary.logical_path = logical_path
            changed = True

        generated = [strm_path]
        if cache_artwork:
            images_before = result.images
            artwork_paths, artwork_complete = await self._download_artwork(
                item, folder, image_client, result, download_remote=download_artwork
            )
            if result.images > images_before:
                changed = True
            generated.extend(artwork_paths)
            self._set_artwork_cache_state(item, artwork_complete)
        elif not download_artwork:
            for name in ("poster.jpg", "fanart.jpg"):
                candidate = folder / name
                if candidate.is_file() and candidate.stat().st_size > 0:
                    generated.append(candidate)
        nfo_path = folder / "movie.nfo"
        if await self._write_item_nfo_async(nfo_path, item):
            changed = True
        generated.append(nfo_path)
        result.nfo_files += 1
        if changed:
            result.paths.append(str(folder.relative_to(self.root)))
        return [region_dir, folder], generated

    async def _generate_series(
        self,
        item: MediaItem,
        result: GenerateResult,
        image_client: httpx.AsyncClient,
        cache_artwork: bool,
        fetch_episode_metadata: bool,
        episode_image_size: str,
        *,
        download_artwork: bool = True,
    ) -> tuple[list[Path], list[Path]]:
        root_name = media_type_root(
            "variety"
            if is_variety(item)
            else ("short_drama" if is_short_drama(item) else item.media_type.value)
        )
        folder_name = self._folder_name(item)
        region_dir = ensure_within(
            self.root,
            Path("STRM") / root_name / (
                self._anime_section(item) or media_region(item)
            ),
        )
        show_dir = ensure_within(self.root, region_dir.relative_to(self.root) / folder_name)
        await publication_io(self._ensure_entry_available, show_dir, self._identity_snapshot(item))
        await publication_io(show_dir.mkdir, parents=True, exist_ok=True)
        strm_paths: list[Path] = []
        episode_rows: list[
            tuple[MediaFile, MediaEpisode | None, int, int, Path, str]
        ] = []
        changed = False

        from internal.catalog.dedup import _source_rank
        from internal.catalog.quark_expand import episode_numbers

        used_slots: set[tuple[int, int]] = set()
        fallback_ep = 1
        ordered_files = sorted(item.files, key=_source_rank)
        for mf in ordered_files:
            await asyncio.sleep(0)
            if mf.status != ItemStatus.active:
                continue
            if not any(
                source.status == SourceStatus.available and source.share_file_id
                for source in mf.sources
            ):
                continue
            season = 1
            ep_num = 1
            ep_obj = mf.episode
            if ep_obj:
                season = ep_obj.season_number
                ep_num = ep_obj.episode_number
                if (season, ep_num) in used_slots:
                    continue
            else:
                parsed_s, parsed_e = episode_numbers(mf.filename or "", 0)
                if parsed_e > 0 and (parsed_s, parsed_e) not in used_slots:
                    season, ep_num = parsed_s, parsed_e
                else:
                    while (season, fallback_ep) in used_slots:
                        fallback_ep += 1
                    ep_num = fallback_ep
                    fallback_ep += 1
            used_slots.add((season, ep_num))

            season_dir = show_dir / season_folder(season)
            base = episode_basename(item.title, season, ep_num, item.year)
            strm = season_dir / f"{base}.strm"
            if await publication_io(self._write_strm, strm, mf.id):
                changed = True
            strm_paths.append(strm)
            episode_rows.append((mf, ep_obj, season, ep_num, season_dir, base))
            result.strm_files += 1
            result.episodes += 1

            logical_path = str(strm.relative_to(self.root))
            if mf.logical_path != logical_path:
                mf.logical_path = logical_path
                changed = True

        if strm_paths:
            if await self._write_episode_metadata(
                item,
                episode_rows,
                strm_paths,
                image_client,
                result,
                fetch_remote=fetch_episode_metadata,
                image_size=episode_image_size,
                download_artwork=download_artwork,
            ):
                changed = True
            if cache_artwork:
                images_before = result.images
                artwork_paths, artwork_complete = await self._download_artwork(
                    item, show_dir, image_client, result, download_remote=download_artwork
                )
                if result.images > images_before:
                    changed = True
                strm_paths.extend(artwork_paths)
                self._set_artwork_cache_state(item, artwork_complete)
            elif not download_artwork:
                for name in ("poster.jpg", "fanart.jpg"):
                    candidate = show_dir / name
                    if candidate.is_file() and candidate.stat().st_size > 0:
                        strm_paths.append(candidate)
            nfo_path = show_dir / "tvshow.nfo"
            if await self._write_item_nfo_async(nfo_path, item):
                changed = True
            strm_paths.append(nfo_path)
            result.nfo_files += 1
        if changed:
            result.paths.append(str(show_dir.relative_to(self.root)))
        return [region_dir, show_dir], strm_paths

    async def _write_episode_metadata(
        self,
        item: MediaItem,
        rows: list[
            tuple[MediaFile, MediaEpisode | None, int, int, Path, str]
        ],
        generated: list[Path],
        image_client: httpx.AsyncClient,
        result: GenerateResult,
        *,
        fetch_remote: bool,
        image_size: str,
        download_artwork: bool = True,
    ) -> bool:
        """Write NFO from persisted episode metadata and optionally cache its still image."""
        del fetch_remote
        try:
            item_metadata = json.loads(item.extra_meta or "{}")
        except (TypeError, ValueError):
            item_metadata = {}
        checked: set[str] = set()
        image_size_changed = item_metadata.get("episode_image_size") != image_size
        changed = False
        for _, episode, season, ep_num, season_dir, base in rows:
            await asyncio.sleep(0)
            key = f"{season}:{ep_num}"
            nfo_path = season_dir / f"{base}.nfo"
            thumb_path = season_dir / f"{base}-thumb.jpg"
            still_url = tmdb_image_url(
                episode.still_path if episode else None,
                image_size,
            )
            image_ready = not still_url
            if still_url:
                if (
                    (not image_size_changed or not download_artwork)
                    and thumb_path.is_file()
                    and thumb_path.stat().st_size > 0
                ):
                    image_ready = True
                elif download_artwork:
                    try:
                        response = await image_client.get(still_url)
                        response.raise_for_status()
                        if not response.content:
                            raise ValueError("empty episode artwork response")
                        atomic_write_bytes(thumb_path, response.content)
                        result.images += 1
                        changed = True
                        image_ready = True
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Episode artwork download failed item=%s episode=%s: %s",
                            item.id,
                            key,
                            exc,
                        )
            if thumb_path.is_file() and thumb_path.stat().st_size > 0:
                generated.append(thumb_path)
            if image_ready:
                checked.add(key)
            if await self._write_episode_nfo_async(nfo_path, item, episode, season, ep_num):
                changed = True
            generated.append(nfo_path)
            result.nfo_files += 1

        cached = sorted(
            checked,
            key=lambda value: tuple(int(part) for part in value.split(":", 1)),
        )
        metadata_changed = False
        if item_metadata.get("episode_metadata_cached") != cached:
            item_metadata["episode_metadata_cached"] = cached
            metadata_changed = True
        if item_metadata.get("episode_image_size") != image_size:
            item_metadata["episode_image_size"] = image_size
            metadata_changed = True
        if metadata_changed:
            item.extra_meta = json.dumps(
                item_metadata, ensure_ascii=False, separators=(",", ":")
            )
        return changed

    async def backfill_artwork(
        self,
        item_ids: set[str],
        *,
        concurrency: int = 12,
    ) -> GenerateResult:
        """Cache artwork for already-published items without rebuilding STRM files."""
        result = GenerateResult()
        if not item_ids:
            return result
        rows = list(
            (
                await self.session.execute(
                    select(MediaItem)
                    .where(MediaItem.id.in_(item_ids))
                    .options(
                        selectinload(MediaItem.files).selectinload(MediaFile.sources),
                        selectinload(MediaItem.credits).selectinload(
                            MediaCredit.person
                        ),
                    )
                )
            ).scalars()
        )
        semaphore = asyncio.Semaphore(max(1, concurrency))
        image_client = httpx.AsyncClient(
            timeout=20,
            follow_redirects=True,
            transport=self.transport,
            limits=httpx.Limits(
                max_connections=max(2, concurrency * 2),
                max_keepalive_connections=max(1, concurrency),
            ),
        )

        async def cache_item(item: MediaItem) -> None:
            if not is_publishable_media(item):
                return
            folder = self._artwork_folder(item)
            if not folder.is_dir():
                self._set_artwork_cache_state(item, False)
                result.artwork_failures += 1
                result.errors.append(f"{item.title}: published folder not found")
                return
            images_before = result.images
            async with semaphore:
                _, complete = await self._download_artwork(
                    item, folder, image_client, result
                )
            self._set_artwork_cache_state(item, complete)
            if item.media_type == MediaType.movie:
                nfo_changed = self._write_movie_nfo(folder / "movie.nfo", item)
            else:
                nfo_changed = self._write_tvshow_nfo(folder / "tvshow.nfo", item)
            result.nfo_files += 1
            if result.images > images_before or nfo_changed:
                result.paths.append(str(folder.relative_to(self.root)))

        try:
            async with publication_lease(self.settings):
                await asyncio.gather(*(cache_item(item) for item in rows))
        finally:
            await image_client.aclose()
        result.paths = list(dict.fromkeys(result.paths))
        return result

    async def _download_artwork(
        self,
        item: MediaItem,
        folder: Path,
        client: httpx.AsyncClient,
        result: GenerateResult,
        *,
        download_remote: bool = True,
    ) -> tuple[list[Path], bool]:
        paths: list[Path] = []
        complete = True
        for url, name in (
            (item.poster_path, "poster.jpg"),
            (item.backdrop_path, "fanart.jpg"),
        ):
            if not is_remote_artwork_url(url):
                continue
            destination = folder / name
            if destination.exists() and destination.stat().st_size > 0:
                paths.append(destination)
                continue
            if not download_remote:
                complete = False
                continue
            try:
                response = await client.get(url)
                response.raise_for_status()
                content_type = (response.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                if content_type and not content_type.startswith("image/") and content_type != "application/octet-stream":
                    raise ValueError(f"unexpected artwork content-type: {content_type}")
                if not response.content:
                    raise ValueError("empty artwork response")
                if len(response.content) > 20 * 1024 * 1024:
                    raise ValueError(f"artwork too large: {len(response.content)} bytes")
                atomic_write_bytes(destination, response.content)
                paths.append(destination)
                result.images += 1
            except Exception as exc:  # noqa: BLE001
                complete = False
                logger.warning("Artwork download failed item=%s url=%s: %s", item.id, url, exc)
        if complete:
            result.artwork_items += 1
        elif download_remote:
            result.artwork_failures += 1
        return paths, complete

    def _remove_stale_published_files(
        self,
        expected: set[Path],
        *,
        protected_file_ids: set[str] | None = None,
    ) -> int:
        """Remove stale generated files while retaining imported local artwork."""
        if not self.strm_root.exists():
            return 0
        protected = protected_file_ids or set()
        removed = 0
        for path in self.strm_root.rglob("*"):
            if (
                (path.is_file() or path.is_symlink())
                and path not in expected
                and path.suffix.lower() == ".strm"
            ):
                file_id = self._strm_media_file_id(path)
                if file_id is not None and file_id not in protected:
                    path.unlink(missing_ok=True)
                    removed += 1
        return removed

    def _prune_empty_dirs(self) -> None:
        category_roots = {
            self.strm_root / name
            for name in (
                DOUBAN_HOT_TV_ROOT,
                DOUBAN_HOT_MOVIE_ROOT,
                DOUBAN_HOT_VARIETY_ROOT,
                "电影",
                "电视剧",
                "综艺",
                "短剧",
                "动漫",
                "纪录片",
            )
        }
        for path in sorted(
            (p for p in self.strm_root.rglob("*") if p.is_dir()),
            key=lambda p: len(p.parts),
            reverse=True,
        ):
            if path in category_roots:
                continue
            try:
                path.rmdir()
            except OSError:
                pass

    def _cleanup_orphans(
        self,
        expected: set[Path],
        *,
        preserve_artwork: bool = False,
        protected_item_ids: set[str] | None = None,
    ) -> int:
        """Remove generated folders that are no longer expected."""
        removed = 0
        protected = protected_item_ids or set()
        expected_resolved = {p.resolve() for p in expected}
        for category in (
            DOUBAN_HOT_TV_ROOT,
            DOUBAN_HOT_MOVIE_ROOT,
            DOUBAN_HOT_VARIETY_ROOT,
            DOUBAN_TOP250_ROOT,
            "电影",
            "电视剧",
            "综艺",
            "短剧",
            "动漫",
            "纪录片",
        ):
            cat = self.strm_root / category
            if not cat.exists():
                continue
            is_hot = category in {
                DOUBAN_HOT_TV_ROOT,
                DOUBAN_HOT_MOVIE_ROOT,
                DOUBAN_HOT_VARIETY_ROOT,
                DOUBAN_TOP250_ROOT,
            }
            if is_hot:
                # Remove dangling symlinks inside hot-list views (e.g. after regular entry withdrawal).
                for path in cat.rglob("*"):
                    if path.is_symlink() and not path.exists():
                        path.unlink(missing_ok=True)
                        removed += 1
            for nfo in (*cat.rglob("movie.nfo"), *cat.rglob("tvshow.nfo")):
                child = nfo.parent
                if child.resolve() in expected_resolved or any(child.rglob("*.strm")):
                    continue
                owner = self._entry_streamweave_id(child)
                if owner and owner in protected:
                    continue
                if not is_hot and not owner:
                    continue
                # Only generated sidecars are removable; imported files remain.
                for path in child.rglob("*"):
                    if (
                        (path.is_file() or path.is_symlink())
                        and (
                            path.suffix.lower() == ".nfo"
                            or (is_hot and path.is_symlink())
                            or (not preserve_artwork and LOCAL_ARTWORK_RE.fullmatch(path.name))
                        )
                    ):
                        path.unlink(missing_ok=True)
                        removed += 1
            if not preserve_artwork and not is_hot:
                # Clean leftover artwork-only empty shells under known region/collection
                # buckets that have no .strm, no .nfo, and no user-imported files.
                valid_buckets = set(KNOWN_REGIONS)
                if category == "动漫":
                    valid_buckets.update(("新番", "经典"))
                for bucket in cat.iterdir():
                    if not bucket.is_dir() or bucket.name not in valid_buckets:
                        continue
                    for entry in bucket.iterdir():
                        if not entry.is_dir() or entry.resolve() in expected_resolved:
                            continue
                        files = [p for p in entry.rglob("*") if p.is_file() or p.is_symlink()]
                        if not files:
                            continue
                        if all(LOCAL_ARTWORK_RE.fullmatch(p.name) for p in files):
                            for p in files:
                                p.unlink(missing_ok=True)
                                removed += 1
        return removed
