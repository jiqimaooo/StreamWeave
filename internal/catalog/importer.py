"""Catalog importer interfaces and implementations."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.logging import get_logger
from internal.db.models import (
    ItemStatus,
    MediaEpisode,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
)

logger = get_logger(__name__)


@dataclass
class ImportItem:
    media_type: str
    title: str
    year: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class ImportResult:
    items_created: int = 0
    files_created: int = 0
    episodes_created: int = 0
    sources_created: int = 0
    errors: list[str] = field(default_factory=list)
    media_ids: list[str] = field(default_factory=list)


@dataclass
class SyncResult:
    added: int = 0
    updated: int = 0
    removed: int = 0
    message: str = ""


class CatalogImporter(ABC):
    """Unified catalog import interface. Real search providers implement this later."""

    @abstractmethod
    async def validate_config(self, ctx: Any = None) -> None: ...

    @abstractmethod
    async def preview(self, ctx: Any = None) -> list[ImportItem]: ...

    @abstractmethod
    async def import_data(self, ctx: Any = None) -> ImportResult: ...

    @abstractmethod
    async def sync(self, ctx: Any = None) -> SyncResult: ...


class NotConfiguredImporter(CatalogImporter):
    """Placeholder for providers that are not implemented yet."""

    def __init__(self, name: str):
        self.name = name

    async def validate_config(self, ctx: Any = None) -> None:
        raise NotImplementedError(
            f"{self.name} is not configured. Resource discovery is not available in MVP."
        )

    async def preview(self, ctx: Any = None) -> list[ImportItem]:
        raise NotImplementedError(f"{self.name} is not configured.")

    async def import_data(self, ctx: Any = None) -> ImportResult:
        raise NotImplementedError(f"{self.name} is not configured.")

    async def sync(self, ctx: Any = None) -> SyncResult:
        raise NotImplementedError(f"{self.name} is not configured.")


class QuarkShareImporter(NotConfiguredImporter):
    def __init__(self) -> None:
        super().__init__("QuarkShareImporter")


class RemoteCatalogImporter(NotConfiguredImporter):
    def __init__(self) -> None:
        super().__init__("RemoteCatalogImporter")


class SearchProviderImporter(NotConfiguredImporter):
    def __init__(self) -> None:
        super().__init__("SearchProviderImporter")


def _parse_status(value: str | None, default: ItemStatus = ItemStatus.active) -> ItemStatus:
    if not value:
        return default
    try:
        return ItemStatus(value)
    except ValueError:
        return default


def _parse_source_status(value: str | None) -> SourceStatus:
    if not value:
        return SourceStatus.available
    try:
        return SourceStatus(value)
    except ValueError:
        return SourceStatus.unknown


async def import_catalog_payload(
    session: AsyncSession,
    payload: dict[str, Any],
    *,
    demo_data: bool | None = None,
) -> ImportResult:
    """Import a catalog JSON payload into the database."""
    result = ImportResult()
    items = payload.get("items") or payload.get("media") or []
    if not isinstance(items, list):
        result.errors.append("Invalid catalog: 'items' must be a list")
        return result

    for raw in items:
        try:
            async with session.begin_nested():
                media_id = raw.get("id") or raw.get("media_id")
                media_type_str = raw.get("media_type", "movie")
                try:
                    media_type = MediaType(media_type_str)
                except ValueError:
                    media_type = MediaType.movie

                is_demo = (
                    demo_data
                    if demo_data is not None
                    else bool(raw.get("demo_data", False))
                )
                status = _parse_status(raw.get("status"))

                item = MediaItem(
                    id=media_id,
                    media_type=media_type,
                    title=raw["title"],
                    original_title=raw.get("original_title"),
                    year=raw.get("year"),
                    overview=raw.get("overview"),
                    poster_path=raw.get("poster_path"),
                    backdrop_path=raw.get("backdrop_path"),
                    tmdb_id=str(raw["tmdb_id"]) if raw.get("tmdb_id") else None,
                    status=status,
                    demo_data=is_demo,
                    extra_meta=json.dumps(raw.get("metadata") or {}, ensure_ascii=False),
                )
                session.add(item)
                await session.flush()

                ep_created = 0
                files_created = 0
                sources_created = 0
                episode_map: dict[tuple[int, int], MediaEpisode] = {}
                for ep in raw.get("episodes") or []:
                    ep_key = (int(ep["season_number"]), int(ep["episode_number"]))
                    if ep_key in episode_map:
                        logger.warning(
                            "Skipping duplicate episode S%02dE%02d while importing %s",
                            ep_key[0],
                            ep_key[1],
                            raw.get("title"),
                        )
                        continue
                    episode = MediaEpisode(
                        id=ep.get("id"),
                        media_item_id=item.id,
                        season_number=ep_key[0],
                        episode_number=ep_key[1],
                        title=ep.get("title"),
                        overview=ep.get("overview"),
                    )
                    session.add(episode)
                    await session.flush()
                    episode_map[ep_key] = episode
                    ep_created += 1

                for f in raw.get("files") or []:
                    ep_id = f.get("episode_id")
                    if not ep_id and f.get("season_number") is not None:
                        key = (int(f["season_number"]), int(f["episode_number"]))
                        if key in episode_map:
                            ep_id = episode_map[key].id

                    media_file = MediaFile(
                        id=f.get("id") or f.get("media_file_id"),
                        media_item_id=item.id,
                        episode_id=ep_id,
                        filename=f.get("filename") or f.get("file_name") or "unknown.mkv",
                        logical_path=f.get("logical_path"),
                        file_size=f.get("file_size"),
                        resolution=f.get("resolution"),
                        codec=f.get("codec"),
                        hdr_type=f.get("hdr_type"),
                        status=_parse_status(f.get("status"), status),
                        demo_data=is_demo,
                    )
                    session.add(media_file)
                    await session.flush()
                    files_created += 1

                    for s in f.get("sources") or []:
                        source = MediaSource(
                            id=s.get("id"),
                            media_file_id=media_file.id,
                            provider=s.get("provider", "quark"),
                            share_url=s.get("share_url"),
                            share_id=s.get("share_id"),
                            share_file_id=s.get("share_file_id"),
                            share_parent_id=s.get("share_parent_id"),
                            share_password=s.get("share_password"),
                            priority=int(s.get("priority", 100)),
                            status=_parse_source_status(s.get("status")),
                            demo_data=is_demo,
                        )
                        session.add(source)
                        sources_created += 1

                await session.flush()
            result.items_created += 1
            result.media_ids.append(item.id)
            result.episodes_created += ep_created
            result.files_created += files_created
            result.sources_created += sources_created
        except Exception as exc:  # noqa: BLE001
            logger.exception("Failed to import item %s", raw.get("title"))
            result.errors.append(f"{raw.get('title', '?')}: {exc}")

    await session.flush()
    return result


class ManualJSONImporter(CatalogImporter):
    def __init__(self, session: AsyncSession, payload: dict[str, Any] | None = None):
        self.session = session
        self.payload = payload or {}

    async def validate_config(self, ctx: Any = None) -> None:
        if not self.payload:
            raise ValueError("Empty JSON payload")
        if "items" not in self.payload and "media" not in self.payload:
            raise ValueError("JSON must contain 'items' array")

    async def preview(self, ctx: Any = None) -> list[ImportItem]:
        await self.validate_config()
        items = self.payload.get("items") or self.payload.get("media") or []
        return [
            ImportItem(
                media_type=i.get("media_type", "movie"),
                title=i.get("title", "Untitled"),
                year=i.get("year"),
                raw=i,
            )
            for i in items
        ]

    async def import_data(self, ctx: Any = None) -> ImportResult:
        await self.validate_config()
        return await import_catalog_payload(self.session, self.payload)

    async def sync(self, ctx: Any = None) -> SyncResult:
        result = await self.import_data()
        return SyncResult(added=result.items_created, message="Imported JSON catalog")


class DemoCatalogImporter(CatalogImporter):
    def __init__(self, session: AsyncSession, seed_path: Path):
        self.session = session
        self.seed_path = seed_path

    def _load(self) -> dict[str, Any]:
        if not self.seed_path.exists():
            raise FileNotFoundError(f"Demo seed not found: {self.seed_path}")
        return json.loads(self.seed_path.read_text(encoding="utf-8"))

    async def validate_config(self, ctx: Any = None) -> None:
        data = self._load()
        if "items" not in data:
            raise ValueError("Invalid demo catalog seed")

    async def preview(self, ctx: Any = None) -> list[ImportItem]:
        data = self._load()
        return [
            ImportItem(
                media_type=i.get("media_type", "movie"),
                title=i.get("title", "Untitled"),
                year=i.get("year"),
                raw=i,
            )
            for i in data.get("items", [])
        ]

    async def import_data(self, ctx: Any = None) -> ImportResult:
        data = self._load()
        # Force demo_data true for all seed items
        return await import_catalog_payload(self.session, data, demo_data=True)

    async def sync(self, ctx: Any = None) -> SyncResult:
        result = await self.import_data()
        return SyncResult(added=result.items_created, message="Demo catalog imported")


async def delete_demo_catalog(session: AsyncSession) -> int:
    """Delete all demo_data media items and related rows."""
    from sqlalchemy import delete
    from internal.db.models import (
        MediaEpisode,
        MediaFile,
        MediaSource,
        PersonalCopy,
        PlaybackLog,
        TransferJob,
    )

    result = await session.execute(
        select(MediaItem.id).where(MediaItem.demo_data.is_(True))
    )
    item_ids = [row[0] for row in result.all()]
    if not item_ids:
        return 0

    file_ids = [
        row[0]
        for row in (
            await session.execute(
                select(MediaFile.id).where(MediaFile.media_item_id.in_(item_ids))
            )
        ).all()
    ]

    if file_ids:
        await session.execute(
            delete(MediaSource).where(MediaSource.media_file_id.in_(file_ids))
        )
        await session.execute(
            delete(PersonalCopy).where(PersonalCopy.media_file_id.in_(file_ids))
        )
        await session.execute(
            delete(TransferJob).where(TransferJob.media_file_id.in_(file_ids))
        )
        await session.execute(
            delete(PlaybackLog).where(PlaybackLog.media_file_id.in_(file_ids))
        )
        await session.execute(delete(MediaFile).where(MediaFile.id.in_(file_ids)))

    await session.execute(
        delete(MediaEpisode).where(MediaEpisode.media_item_id.in_(item_ids))
    )
    await session.execute(delete(MediaItem).where(MediaItem.id.in_(item_ids)))
    await session.flush()
    return len(item_ids)
