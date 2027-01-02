"""StreamWeave API entrypoint."""

from __future__ import annotations

import asyncio
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

# Ensure project root on path
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from internal.common.logging import setup_logging
from internal.common.redis import close_redis_client, get_redis_client
from adapters.quark.factory import shutdown_quark_adapters
from internal.config.settings import get_settings, warn_unknown_env_keys
from internal.version import get_build_info
from internal.db.base import close_db, get_session_factory, init_db
from internal.db.models import AdminUser
from internal.security.auth import REFRESHED_TOKEN_HEADER, hash_password
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from fastapi.responses import JSONResponse

from apps.api.routes import (
    auth,
    catalog,
    dashboard,
    directed_search,
    douban_collections,
    douban_wish,
    maintenance,
    media_management,
    watchlist,
    incidents,
    playback,
    search_sources,
    seed_bootstrap,
    settings as settings_routes,
    snapshot,
    system,
    tasks,
)


setup_logging()
app_settings = get_settings()


async def ensure_admin() -> None:
    factory = get_session_factory()
    async with factory() as session:
        result = await session.execute(
            select(AdminUser).where(AdminUser.username == app_settings.admin_username)
        )
        user = result.scalar_one_or_none()
        if not user:
            session.add(
                AdminUser(
                    username=app_settings.admin_username,
                    password_hash=await asyncio.to_thread(hash_password, app_settings.admin_password),
                )
            )
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                # Another API process may have initialized the same admin.
                if not await session.scalar(select(AdminUser.id).where(AdminUser.username == app_settings.admin_username)):
                    raise


async def close_playback_clients(app: FastAPI) -> None:
    clients = [app.state.playback_http_client, *app.state.playback_http_client_retired]
    # Every registered client is closed, including when another close raises.
    async with AsyncExitStack() as stack:
        seen = set()
        for client in clients:
            if id(client) not in seen:
                seen.add(id(client))
                stack.push_async_callback(playback._close_client, client)


@asynccontextmanager
async def lifespan(app: FastAPI):
    from internal.playback.prewarm import shutdown_prewarm_tasks
    setup_logging()
    warn_unknown_env_keys()
    async with AsyncExitStack() as stack:
        stack.push_async_callback(close_db)
        stack.push_async_callback(close_redis_client)
        stack.push_async_callback(shutdown_quark_adapters)
        app_settings.media_library_path.mkdir(parents=True, exist_ok=True)
        app_settings.mock_quark_cache_path.mkdir(parents=True, exist_ok=True)
        app_settings.logs_path.mkdir(parents=True, exist_ok=True)
        await init_db()
        await ensure_admin()
        app.state.playback_session_cache = {}
        app.state.playback_http_client_lock = asyncio.Lock()
        app.state.playback_http_client_responses = {}
        app.state.playback_http_client_inflight = []
        app.state.playback_http_client_retired = []
        app.state.playback_http_client = playback.create_playback_http_client()
        stack.push_async_callback(close_playback_clients, app)
        stack.push_async_callback(shutdown_prewarm_tasks)
        yield


app = FastAPI(
    title="StreamWeave API",
    version=get_build_info(app_settings)["base_version"],
    description="Cloud-drive STRM discovery, publishing, and playback service",
    lifespan=lifespan,
)

_cors_origins = app_settings.cors_origin_list
_cors_credentials = not (app_settings.app_env == "production" and "*" in _cors_origins)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_cors_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[REFRESHED_TOKEN_HEADER],
)

app.include_router(auth.router, prefix="/api/v1")
app.include_router(dashboard.router, prefix="/api/v1")
app.include_router(directed_search.router, prefix="/api/v1")
app.include_router(maintenance.router, prefix="/api/v1")
app.include_router(media_management.router, prefix="/api/v1")
app.include_router(watchlist.router, prefix="/api/v1")
app.include_router(douban_wish.router, prefix="/api/v1")
app.include_router(douban_collections.router, prefix="/api/v1")
app.include_router(incidents.router, prefix="/api/v1")
app.include_router(catalog.router, prefix="/api/v1")
app.include_router(snapshot.router, prefix="/api/v1")
app.include_router(seed_bootstrap.router, prefix="/api/v1")
app.include_router(playback.router, prefix="/api/v1")
app.include_router(search_sources.router, prefix="/api/v1")
app.include_router(settings_routes.router, prefix="/api/v1")
app.include_router(system.router, prefix="/api/v1")
app.include_router(tasks.router, prefix="/api/v1")


@app.get("/health")
async def health():
    build = get_build_info(app_settings)
    return {
        "status": "ok",
        "app": app_settings.app_name,
        "quark_mode": app_settings.quark_adapter_mode,
        "version": build["version"],
        "git_sha": build["git_sha"],
        "build_time": build["build_time"],
        "install_mode": build["install_mode"],
        "image_tag": build["image_tag"],
    }


@app.get("/")
async def root():
    return {
        "name": "StreamWeave",
        "docs": "/docs",
        "health": "/health",
        "quark_adapter_mode": app_settings.quark_adapter_mode,
    }


@app.get("/ready")
async def ready():
    """Readiness proves dependencies are reachable, without changing their data."""
    checks = {"database": False, "redis": False}
    try:
        async with asyncio.timeout(4):
            async with get_session_factory()() as session:
                checks["database"] = bool(await session.scalar(text("SELECT 1")))
            client = await get_redis_client()
            checks["redis"] = bool(await client.ping()) if client else app_settings.app_env == "test"
    except Exception:
        pass
    ok = all(checks.values())
    return JSONResponse({"status": "ok" if ok else "unavailable", **checks}, status_code=200 if ok else 503)
