"""Render and atomically update metadata-only NFO sidecars."""

from __future__ import annotations

import json
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from internal.db.models import MediaItem, MediaType
from internal.discovery.tmdb import tmdb_image_url


@dataclass(frozen=True)
class CreditView:
    person_id: str
    name: str
    original_name: str | None
    profile_path: str | None
    credit_type: str
    role_name: str | None
    display_order: int


@dataclass(frozen=True)
class EpisodeView:
    id: str
    season_number: int
    episode_number: int
    title: str | None
    overview: str | None
    air_date: object | None
    runtime_minutes: int | None
    rating: float | None
    vote_count: int | None
    still_path: str | None
    tmdb_id: str | None


@dataclass(frozen=True)
class NfoUpdate:
    path: Path
    content: bytes
    refresh_path: str
    state: Literal["create", "update", "unchanged"]


def _json_list(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(entry).strip() for entry in parsed if str(entry).strip()]


def _json_object(value: str | None) -> dict[str, object]:
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


_INVALID_XML_10_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _xml_safe(value: object) -> str:
    return _INVALID_XML_10_RE.sub("", str(value))


def _add_text(root: ET.Element, tag: str, value: object | None) -> None:
    if value is None:
        return
    cleaned = _xml_safe(value)
    if cleaned.strip() == "":
        return
    ET.SubElement(root, tag).text = cleaned


def _add_unique_ids(root: ET.Element, item: MediaItem) -> None:
    if item.tmdb_id:
        _add_text(root, "tmdbid", item.tmdb_id)
        ET.SubElement(root, "uniqueid", type="tmdb", default="true").text = _xml_safe(
            item.tmdb_id
        )
    for raw_key, raw_value in sorted(_json_object(item.external_ids).items()):
        if raw_value in (None, ""):
            continue
        key = str(raw_key).lower()
        provider = key[:-3] if key.endswith("_id") else key
        if provider in {"tmdb", "id"}:
            continue
        ET.SubElement(root, "uniqueid", type=provider, default="false").text = _xml_safe(
            raw_value
        )
    ET.SubElement(
        root,
        "uniqueid",
        type="streamweave",
        default="false" if item.tmdb_id else "true",
    ).text = _xml_safe(item.id)


def _add_credits(root: ET.Element, credits: list[CreditView]) -> None:
    order = {"director": 0, "writer": 1, "creator": 1, "cast": 2, "guest": 2}
    for credit in sorted(
        credits,
        key=lambda row: (
            order.get(row.credit_type, 9),
            row.display_order,
            row.person_id,
            row.role_name or "",
        ),
    ):
        if credit.credit_type == "director":
            _add_text(root, "director", credit.name)
        elif credit.credit_type in {"writer", "creator"}:
            _add_text(root, "credits", credit.name)
        elif credit.credit_type in {"cast", "guest"}:
            actor = ET.SubElement(root, "actor")
            _add_text(actor, "name", credit.name)
            _add_text(actor, "role", credit.role_name)
            thumb = tmdb_image_url(credit.profile_path, "w185")
            _add_text(actor, "thumb", thumb)
            _add_text(actor, "order", credit.display_order)


def _add_local_artwork(root: ET.Element, folder: Path) -> None:
    for extension in (".jpg", ".jpeg", ".png", ".webp"):
        poster = folder / f"poster{extension}"
        if poster.is_file():
            _add_text(root, "thumb", poster.name)
            break
    for extension in (".jpg", ".jpeg", ".png", ".webp"):
        fanart_path = folder / f"fanart{extension}"
        if fanart_path.is_file():
            fanart = ET.SubElement(root, "fanart")
            _add_text(fanart, "thumb", fanart_path.name)
            break


def _render(root: ET.Element) -> bytes:
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def render_item_nfo(
    item: MediaItem,
    credits: list[CreditView],
    folder: Path,
) -> bytes:
    is_movie = item.media_type == MediaType.movie
    root = ET.Element("movie" if is_movie else "tvshow")
    _add_text(root, "title", item.title)
    _add_text(root, "originaltitle", item.original_title)
    _add_text(root, "year", item.year)
    _add_text(root, "premiered", item.premiere_date)
    _add_text(root, "plot", item.overview)
    _add_text(root, "tagline", item.tagline)
    for value in _json_list(item.genres):
        _add_text(root, "genre", value)
    for value in _json_list(item.countries):
        _add_text(root, "country", value)
    for value in _json_list(item.studios):
        _add_text(root, "studio", value)
    _add_text(root, "runtime", item.runtime_minutes)
    _add_text(root, "rating", item.rating)
    _add_text(root, "votes", item.vote_count)
    _add_text(root, "mpaa", item.certification)
    _add_text(root, "language", item.original_language)
    if not is_movie:
        metadata = _json_object(item.extra_meta)
        _add_text(root, "status", metadata.get("series_status"))
    _add_credits(root, credits)
    _add_unique_ids(root, item)
    _add_local_artwork(root, folder)
    if item.demo_data:
        _add_text(root, "tag", "demo_data")
        if not item.tagline:
            _add_text(root, "tagline", "DEMO DATA — not a real resource")
    return _render(root)


def render_episode_nfo(
    item: MediaItem,
    episode: EpisodeView,
    credits: list[CreditView],
    nfo_path: Path,
) -> bytes:
    root = ET.Element("episodedetails")
    _add_text(root, "title", episode.title or f"Episode {episode.episode_number}")
    _add_text(root, "showtitle", item.title)
    _add_text(root, "season", episode.season_number)
    _add_text(root, "episode", episode.episode_number)
    _add_text(root, "plot", episode.overview)
    _add_text(root, "aired", episode.air_date)
    _add_text(root, "runtime", episode.runtime_minutes)
    _add_text(root, "rating", episode.rating)
    _add_text(root, "votes", episode.vote_count)
    _add_credits(root, credits)
    local_thumb = nfo_path.with_name(f"{nfo_path.stem}-thumb.jpg")
    thumb = local_thumb.name if local_thumb.is_file() else tmdb_image_url(
        episode.still_path
    )
    _add_text(root, "thumb", thumb)
    if episode.tmdb_id:
        ET.SubElement(root, "uniqueid", type="tmdb", default="true").text = str(
            episode.tmdb_id
        )
    ET.SubElement(
        root,
        "uniqueid",
        type="streamweave",
        default="false" if episode.tmdb_id else "true",
    ).text = episode.id
    if item.demo_data:
        _add_text(root, "tag", "demo_data")
    return _render(root)


def plan_nfo_update(path: Path, content: bytes, refresh_path: str) -> NfoUpdate:
    if path.is_symlink():
        raise ValueError(f"refusing to replace NFO symlink: {path}")
    if not path.exists():
        state: Literal["create", "update", "unchanged"] = "create"
    else:
        state = "unchanged" if path.read_bytes() == content else "update"
    return NfoUpdate(path=path, content=content, refresh_path=refresh_path, state=state)


def write_nfo_update(update: NfoUpdate) -> bool:
    """Write one planned NFO without creating directories; return whether it changed."""
    if update.state == "unchanged":
        return False
    if not update.path.parent.is_dir():
        raise FileNotFoundError(f"NFO parent no longer exists: {update.path.parent}")
    if update.path.is_symlink():
        raise ValueError(f"refusing to replace NFO symlink: {update.path}")
    descriptor, temporary_name = tempfile.mkstemp(
        dir=update.path.parent,
        prefix=f".{update.path.name}.",
        suffix=".tmp",
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(update.content)
            stream.flush()
            os.fsync(stream.fileno())
        if update.path.is_file():
            os.chmod(temporary, update.path.stat().st_mode)
        os.replace(temporary, update.path)
    finally:
        temporary.unlink(missing_ok=True)
    return True
