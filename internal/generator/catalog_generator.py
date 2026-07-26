"""Generate Emby-friendly media library (STRM / NFO / posters) from catalog."""

from __future__ import annotations

import xml.etree.ElementTree as ET
import os
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
import httpx
from sqlalchemy import select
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
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    ItemStatus,
    MediaEpisode,
    MediaFile,
    MediaItem,
    MediaType,
    SourceStatus,
)
from internal.failures.registry import FailureRegistry

logger = get_logger(__name__)
DOUBAN_HOT_MOVIE_ROOT = "豆瓣热门电影"
DOUBAN_HOT_TV_ROOT = "豆瓣热门剧集"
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


def is_short_drama(item: MediaItem) -> bool:
    return False  # 短剧已禁用


def is_publishable_media(item: MediaItem) -> bool:
    """Reject obvious non-film posts before they can become visible STRM entries."""
    title = (item.title or "").strip()
    if not (title and title.lower() != "unknown" and not NON_MEDIA_TITLE_RE.search(title)):
        return False
    try:
        metadata = json.loads(item.extra_meta or "{}")
    except (TypeError, ValueError):
        metadata = {}
    return metadata.get("publishable", True) is not False


def media_region(item: MediaItem) -> str:
    try:
        metadata = json.loads(item.extra_meta or "{}")
    except (TypeError, ValueError):
        metadata = {}
    return sanitize_name(str(metadata.get("region") or "其他"))


@dataclass
class GenerateResult:
    movies: int = 0
    shows: int = 0
    episodes: int = 0
    strm_files: int = 0
    nfo_files: int = 0
    images: int = 0
    removed: int = 0
    errors: list[str] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)


class CatalogGenerator:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings | None = None,
    ):
        self.session = session
        self.settings = settings or get_settings()
        # Always resolve so relative_to() works after ensure_within()
        self.root = Path(self.settings.media_library_path).expanduser().resolve()
        self.strm_root = self.root / "STRM"
        self.link_root = self.root / ".strm-links"
        self.failures = FailureRegistry(self.settings)

    def _play_url(self, media_file_id: str) -> str:
        base = self.settings.public_api_base.rstrip("/")
        token = self.settings.play_token
        return f"{base}/api/v1/play/{media_file_id}?token={token}"

    def _write_strm(self, path: Path, media_file_id: str) -> None:
        content = self._play_url(media_file_id) + "\n"
        if not re.fullmatch(r"[A-Za-z0-9_-]+", media_file_id):
            raise ValueError(f"Unsafe media file id: {media_file_id}")
        canonical = self.link_root / f"{media_file_id}.strm"
        # Older runs could leave a canonical entry as a broken/self-referencing
        # symlink. Canonical entries must always be regular files.
        if canonical.is_symlink():
            canonical.unlink()
        try:
            canonical_is_current = (
                canonical.is_file()
                and canonical.read_text(encoding="utf-8") == content
            )
        except (OSError, UnicodeError):
            canonical_is_current = False
        if not canonical_is_current:
            atomic_write_text(canonical, content)

        path.parent.mkdir(parents=True, exist_ok=True)
        relative_target = os.path.relpath(canonical, start=path.parent)
        if path.is_symlink() and os.readlink(path) == relative_target:
            return
        if path.is_symlink() or path.exists():
            path.unlink()
        # Relative links remain valid when the library is bind-mounted into
        # OpenList or Emby under a different container path.
        path.symlink_to(relative_target)

    def _write_movie_nfo(self, path: Path, item: MediaItem) -> None:
        root = ET.Element("movie")
        ET.SubElement(root, "title").text = item.title
        if item.original_title:
            ET.SubElement(root, "originaltitle").text = item.original_title
        if item.year:
            ET.SubElement(root, "year").text = str(item.year)
        if item.overview:
            ET.SubElement(root, "plot").text = item.overview
        if item.tmdb_id:
            ET.SubElement(root, "tmdbid").text = item.tmdb_id
            ET.SubElement(root, "uniqueid", type="tmdb", default="true").text = item.tmdb_id
        poster = self._local_artwork_name(path.parent, "poster")
        if poster:
            ET.SubElement(root, "thumb").text = poster
        fanart_name = self._local_artwork_name(path.parent, "fanart")
        if fanart_name:
            fanart = ET.SubElement(root, "fanart")
            ET.SubElement(fanart, "thumb").text = fanart_name
        ET.SubElement(
            root,
            "uniqueid",
            type="streamweave",
            default="false" if item.tmdb_id else "true",
        ).text = item.id
        # Mark demo clearly
        if item.demo_data:
            ET.SubElement(root, "tag").text = "demo_data"
            ET.SubElement(root, "tagline").text = "DEMO DATA — not a real resource"
        self._write_xml(path, root)

    def _write_tvshow_nfo(self, path: Path, item: MediaItem) -> None:
        root = ET.Element("tvshow")
        ET.SubElement(root, "title").text = item.title
        if item.original_title:
            ET.SubElement(root, "originaltitle").text = item.original_title
        if item.year:
            ET.SubElement(root, "year").text = str(item.year)
        if item.overview:
            ET.SubElement(root, "plot").text = item.overview
        if item.tmdb_id:
            ET.SubElement(root, "tmdbid").text = item.tmdb_id
            ET.SubElement(root, "uniqueid", type="tmdb", default="true").text = item.tmdb_id
        poster = self._local_artwork_name(path.parent, "poster")
        if poster:
            ET.SubElement(root, "thumb").text = poster
        fanart_name = self._local_artwork_name(path.parent, "fanart")
        if fanart_name:
            fanart = ET.SubElement(root, "fanart")
            ET.SubElement(fanart, "thumb").text = fanart_name
        ET.SubElement(
            root,
            "uniqueid",
            type="streamweave",
            default="false" if item.tmdb_id else "true",
        ).text = item.id
        if item.demo_data:
            ET.SubElement(root, "tag").text = "demo_data"
            ET.SubElement(root, "tagline").text = "DEMO DATA — not a real resource"
        self._write_xml(path, root)

    def _write_episode_nfo(
        self,
        path: Path,
        item: MediaItem,
        episode: MediaEpisode | None,
        season: int,
        ep_num: int,
    ) -> None:
        root = ET.Element("episodedetails")
        title = (episode.title if episode and episode.title else f"Episode {ep_num}")
        ET.SubElement(root, "title").text = title
        ET.SubElement(root, "showtitle").text = item.title
        ET.SubElement(root, "season").text = str(season)
        ET.SubElement(root, "episode").text = str(ep_num)
        if episode and episode.overview:
            ET.SubElement(root, "plot").text = episode.overview
        if item.demo_data:
            ET.SubElement(root, "tag").text = "demo_data"
        self._write_xml(path, root)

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
    ) -> GenerateResult:
        self.root.mkdir(parents=True, exist_ok=True)
        self.link_root.mkdir(parents=True, exist_ok=True)
        for sub in (
            DOUBAN_HOT_TV_ROOT,
            DOUBAN_HOT_MOVIE_ROOT,
            "电影",
            "电视剧",
            "短剧",
            "动漫",
            "纪录片",
        ):
            (self.strm_root / sub).mkdir(parents=True, exist_ok=True)

        result = GenerateResult()
        q = select(MediaItem).options(
            selectinload(MediaItem.files).selectinload(MediaFile.episode),
            selectinload(MediaItem.files).selectinload(MediaFile.sources),
            selectinload(MediaItem.episodes),
        ).execution_options(populate_existing=True)
        if not include_inactive:
            q = q.where(MediaItem.status.in_([ItemStatus.active, ItemStatus.unmatched]))
        if item_ids is not None:
            if not item_ids:
                return GenerateResult()
            q = q.where(MediaItem.id.in_(item_ids))

        rows = (await self.session.execute(q)).scalars().all()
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
        expected_dirs: set[Path] = set()
        expected_files: set[Path] = set()

        image_client = httpx.AsyncClient(timeout=20, follow_redirects=True)
        try:
            for item in rows:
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
                    continue
                try:
                    cache_artwork = item.id in douban_hot_items
                    if item.media_type == MediaType.movie:
                        dirs, files = await self._generate_movie(
                            item, result, image_client, cache_artwork
                        )
                        expected_dirs.update(dirs)
                        expected_files.update(files)
                        if item.id in douban_hot_items:
                            hot_dirs, hot_files = self._mirror_hot_paths(
                                files,
                                self.strm_root / "电影",
                                self.strm_root / DOUBAN_HOT_MOVIE_ROOT,
                                douban_hot_items[item.id],
                            )
                            expected_dirs.update(hot_dirs)
                            expected_files.update(hot_files)
                        result.movies += 1
                    elif item.media_type in (
                        MediaType.tv,
                        MediaType.anime,
                        MediaType.documentary,
                    ):
                        dirs, files = await self._generate_series(
                            item, result, image_client, cache_artwork
                        )
                        expected_dirs.update(dirs)
                        expected_files.update(files)
                        if (
                            item.id in douban_hot_items
                            and item.media_type == MediaType.tv
                            and not is_short_drama(item)
                        ):
                            hot_dirs, hot_files = self._mirror_hot_paths(
                                files,
                                self.strm_root / "电视剧",
                                self.strm_root / DOUBAN_HOT_TV_ROOT,
                                douban_hot_items[item.id],
                            )
                            expected_dirs.update(hot_dirs)
                            expected_files.update(hot_files)
                        result.shows += 1
                    self.failures.resolve("generate", f"media_item:{item.id}")
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Generate failed for %s", item.title)
                    result.errors.append(f"{item.title}: {exc}")
                    self.failures.record(
                        "generate",
                        f"media_item:{item.id}",
                        item.title,
                        str(exc),
                        detail={"media_item_id": item.id},
                    )
        finally:
            await image_client.aclose()

        if item_ids is None:
            result.removed += self._remove_stale_published_files(expected_files)
            # Remove orphaned active-looking folders only under known roots (safe cleanup)
            result.removed += self._cleanup_orphans(expected_dirs)
            self._prune_empty_dirs()
        return result

    def _mirror_hot_paths(
        self,
        paths: list[Path],
        source_root: Path,
        hot_root: Path,
        rank: int | None,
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
            alias = ensure_within(
                self.root,
                hot_root.relative_to(self.root) / relative,
            )
            alias.parent.mkdir(parents=True, exist_ok=True)
            relative_target = os.path.relpath(source.resolve(), start=alias.parent)
            if not (alias.is_symlink() and os.readlink(alias) == relative_target):
                if alias.is_symlink() or alias.exists():
                    alias.unlink()
                alias.symlink_to(relative_target)
            files.add(alias)
            parent = alias.parent
            while parent != hot_root.parent:
                directories.add(parent)
                if parent == hot_root:
                    break
                parent = parent.parent
        return directories, files

    async def _generate_movie(
        self,
        item: MediaItem,
        result: GenerateResult,
        image_client: httpx.AsyncClient,
        cache_artwork: bool,
    ) -> tuple[list[Path], list[Path]]:
        folder_name = movie_folder(item.title, item.year)
        region_dir = ensure_within(
            self.root, Path("STRM") / "电影" / media_region(item)
        )
        folder = ensure_within(self.root, region_dir.relative_to(self.root) / folder_name)
        folder.mkdir(parents=True, exist_ok=True)

        active_files = [
            f
            for f in item.files
            if f.status in (ItemStatus.active, ItemStatus.unmatched)
            and any(
                source.status == SourceStatus.available and source.share_file_id
                for source in f.sources
            )
        ]
        if not active_files:
            return [region_dir, folder], []

        # One primary strm for the movie folder (first active file)
        primary = active_files[0]
        strm_path = folder / movie_strm_name(item.title, item.year)
        self._write_strm(strm_path, primary.id)
        result.strm_files += 1
        logical_path = str(strm_path.relative_to(self.root))
        if primary.logical_path != logical_path:
            primary.logical_path = logical_path

        generated = [strm_path]
        nfo_path = folder / "movie.nfo"
        self._write_movie_nfo(nfo_path, item)
        generated.append(nfo_path)
        result.nfo_files += 1
        if cache_artwork:
            generated.extend(
                await self._download_artwork(item, folder, image_client, result)
            )
        result.paths.append(str(folder.relative_to(self.root)))
        return [region_dir, folder], generated

    async def _generate_series(
        self,
        item: MediaItem,
        result: GenerateResult,
        image_client: httpx.AsyncClient,
        cache_artwork: bool,
    ) -> tuple[list[Path], list[Path]]:
        root_name = media_type_root(
            "short_drama" if is_short_drama(item) else item.media_type.value
        )
        folder_name = movie_folder(item.title, item.year)
        region_dir = ensure_within(
            self.root, Path("STRM") / root_name / media_region(item)
        )
        show_dir = ensure_within(self.root, region_dir.relative_to(self.root) / folder_name)
        show_dir.mkdir(parents=True, exist_ok=True)
        strm_paths: list[Path] = []

        for mf in item.files:
            if mf.status not in (ItemStatus.active, ItemStatus.unmatched):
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
            elif mf.filename:
                # best-effort already linked via import
                pass

            season_dir = show_dir / season_folder(season)
            season_dir.mkdir(parents=True, exist_ok=True)
            base = episode_basename(item.title, season, ep_num, item.year)
            strm = season_dir / f"{base}.strm"
            self._write_strm(strm, mf.id)
            strm_paths.append(strm)
            result.strm_files += 1
            result.episodes += 1

            logical_path = str(strm.relative_to(self.root))
            if mf.logical_path != logical_path:
                mf.logical_path = logical_path

        if strm_paths:
            nfo_path = show_dir / "tvshow.nfo"
            self._write_tvshow_nfo(nfo_path, item)
            strm_paths.append(nfo_path)
            result.nfo_files += 1
            if cache_artwork:
                strm_paths.extend(
                    await self._download_artwork(
                        item, show_dir, image_client, result
                    )
                )
        result.paths.append(str(show_dir.relative_to(self.root)))
        return [region_dir, show_dir], strm_paths

    async def _download_artwork(
        self,
        item: MediaItem,
        folder: Path,
        client: httpx.AsyncClient,
        result: GenerateResult,
    ) -> list[Path]:
        paths: list[Path] = []
        for url, name in (
            (item.poster_path, "poster.jpg"),
            (item.backdrop_path, "fanart.jpg"),
        ):
            if not url:
                continue
            destination = folder / name
            if destination.exists() and destination.stat().st_size > 0:
                paths.append(destination)
                continue
            try:
                response = await client.get(url)
                response.raise_for_status()
                atomic_write_bytes(destination, response.content)
                paths.append(destination)
                result.images += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("Artwork download failed item=%s url=%s: %s", item.id, url, exc)
        return paths

    def _remove_stale_published_files(self, expected: set[Path]) -> int:
        """Remove stale generated files while retaining imported local artwork."""
        if not self.strm_root.exists():
            return 0
        removed = 0
        for path in self.strm_root.rglob("*"):
            if (
                (path.is_file() or path.is_symlink())
                and path not in expected
                and not LOCAL_ARTWORK_RE.fullmatch(path.name)
            ):
                path.unlink(missing_ok=True)
                removed += 1
        return removed

    def _prune_empty_dirs(self) -> None:
        category_roots = {
            self.strm_root / name
            for name in (
                DOUBAN_HOT_TV_ROOT,
                DOUBAN_HOT_MOVIE_ROOT,
                "电影",
                "电视剧",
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

    def _cleanup_orphans(self, expected: set[Path]) -> int:
        """Remove generated folders that are no longer expected."""
        removed = 0
        expected_resolved = {p.resolve() for p in expected}
        for category in (
            DOUBAN_HOT_TV_ROOT,
            DOUBAN_HOT_MOVIE_ROOT,
            "电影",
            "电视剧",
            "短剧",
            "动漫",
            "纪录片",
        ):
            cat = self.strm_root / category
            if not cat.exists():
                continue
            for child in cat.iterdir():
                if not child.is_dir():
                    continue
                if child.resolve() not in expected_resolved:
                    # Only remove if it looks like our generated content (has strm)
                    has_strm = any(child.rglob("*.strm"))
                    if has_strm and expected:
                        # leave cleanup aggressive only when we have a full expected set
                        import shutil

                        shutil.rmtree(child, ignore_errors=True)
                        removed += 1
                        logger.info("Removed orphan media folder: %s", child)
        return removed
