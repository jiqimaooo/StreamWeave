from __future__ import annotations

from fastapi import APIRouter, HTTPException
from sqlalchemy import select

from apps.api.deps import AppSettings, CurrentAdmin, DbSession
from internal.db.models import MediaItem
from internal.emby.client import EmbyClient
from internal.generator.catalog_generator import CatalogGenerator
from internal.catalog.quark_expand import expand_quark_shares
from internal.discovery.tmdb import (
    TMDBClient,
    hydrate_tmdb_metadata,
    match_trending_catalog,
)
from adapters.quark.direct import DirectQuarkAdapter
from adapters.quark.factory import get_quark_adapter

router = APIRouter(prefix="/catalog", tags=["catalog"])


@router.post("/regenerate")
async def regenerate(db: DbSession, settings: AppSettings, admin: CurrentAdmin):
    gen = CatalogGenerator(db, settings)
    result = await gen.generate_all()
    emby = await EmbyClient(settings).refresh_all_configured()
    return {
        "movies": result.movies,
        "shows": result.shows,
        "strm_files": result.strm_files,
        "nfo_files": result.nfo_files,
        "images": result.images,
        "errors": result.errors,
        "emby_refresh": emby,
    }


@router.post("/expand-quark-shares")
async def expand_sources(
    db: DbSession, settings: AppSettings, admin: CurrentAdmin, limit: int = 100
):
    adapter = get_quark_adapter(settings)
    if not isinstance(adapter, DirectQuarkAdapter):
        raise HTTPException(status_code=400, detail="QUARK_ADAPTER_MODE must be direct")
    expanded = await expand_quark_shares(db, adapter, limit=max(1, min(limit, 1000)))
    generated = await CatalogGenerator(db, settings).generate_all()
    emby = await EmbyClient(settings).refresh_all_configured()
    return {
        "items_scanned": expanded.items_scanned,
        "items_expanded": expanded.items_expanded,
        "files_created": expanded.files_created,
        "errors": expanded.errors + generated.errors,
        "strm_files": generated.strm_files,
        "emby_refresh": emby,
    }


@router.get("/discover/tmdb/trending")
async def tmdb_trending(
    settings: AppSettings,
    admin: CurrentAdmin,
    media_type: str = "movie",
    pages: int = 1,
):
    client = TMDBClient(settings)
    if not client.configured:
        raise HTTPException(status_code=400, detail="TMDB credentials are not configured")
    return {
        "items": await client.trending(media_type, pages=max(1, min(pages, 10)))
    }


@router.post("/discover/tmdb/match")
async def tmdb_match(
    db: DbSession, settings: AppSettings, admin: CurrentAdmin, pages: int = 2
):
    client = TMDBClient(settings)
    if not client.configured:
        raise HTTPException(status_code=400, detail="TMDB credentials are not configured")
    result = await match_trending_catalog(db, client, pages=max(1, min(pages, 10)))
    generated = await CatalogGenerator(db, settings).generate_all()
    emby = await EmbyClient(settings).refresh_all_configured()
    return {
        "trending": result.trending,
        "matched": result.matched,
        "strm_files": generated.strm_files,
        "emby_refresh": emby,
    }


@router.get("/items")
async def list_items(db: DbSession, admin: CurrentAdmin):
    result = await db.execute(select(MediaItem).order_by(MediaItem.created_at.desc()))
    items = result.scalars().all()
    return [
        {
            "id": i.id,
            "media_type": i.media_type.value,
            "title": i.title,
            "year": i.year,
            "status": i.status.value,
            "tmdb_id": i.tmdb_id,
            "poster_path": i.poster_path,
        }
        for i in items
    ]


@router.post("/items/{media_item_id}/refresh-metadata")
async def refresh_item_metadata(
    media_item_id: str,
    db: DbSession,
    settings: AppSettings,
    admin: CurrentAdmin,
):
    item = await db.get(MediaItem, media_item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="媒体条目不存在")
    if not item.tmdb_id:
        raise HTTPException(status_code=400, detail="媒体条目没有 TMDB ID")
    client = TMDBClient(settings)
    if not client.configured:
        raise HTTPException(status_code=400, detail="TMDB 凭据尚未配置")
    episode_errors = await hydrate_tmdb_metadata(db, client, item)
    generated = await CatalogGenerator(db, settings).generate_all(
        item_ids={item.id}, fetch_episode_metadata=False
    )
    emby = (
        await EmbyClient(settings).notify_media_updated(generated.paths)
        if generated.paths
        else {"ok": True, "updated": 0}
    )
    return {
        "media_item_id": item.id,
        "metadata_refreshed": True,
        "episode_errors": episode_errors,
        "nfo_files": generated.nfo_files,
        "generation_errors": generated.errors,
        "emby_refresh": emby,
    }
