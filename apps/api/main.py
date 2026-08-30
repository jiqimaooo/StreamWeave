"""StreamWeave API entrypoint."""

from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path

# Ensure project root on path
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from internal.common.logging import setup_logging
from internal.config.settings import get_settings
from internal.db.base import get_session_factory, init_db
from internal.db.models import AdminUser
from internal.security.auth import hash_password
from sqlalchemy import select

from apps.api.routes import (
    auth,
    catalog,
    dashboard,
    directed_search,
    maintenance,
    playback,
    search_sources,
    settings as settings_routes,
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
                    password_hash=hash_password(app_settings.admin_password),
                )
            )
            await session.commit()


@asynccontextmanager
async def lifespan(app: FastAPI):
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
    try:
        yield
    finally:
        clients = [app.state.playback_http_client]
        clients.extend(app.state.playback_http_client_retired)
        seen = set()
        for client in clients:
            if id(client) in seen:
                continue
            seen.add(id(client))
            await playback._close_client(client)


app = FastAPI(
    title="StreamWeave API",
    version="0.1.0",
    description="Cloud-drive STRM discovery, publishing, and playback service",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=app_settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router, prefix="/api/v1")
app.include_router(dashboard.router, prefix="/api/v1")
app.include_router(directed_search.router, prefix="/api/v1")
app.include_router(maintenance.router, prefix="/api/v1")
app.include_router(catalog.router, prefix="/api/v1")
app.include_router(playback.router, prefix="/api/v1")
app.include_router(search_sources.router, prefix="/api/v1")
app.include_router(settings_routes.router, prefix="/api/v1")
app.include_router(system.router, prefix="/api/v1")
app.include_router(tasks.router, prefix="/api/v1")


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "app": app_settings.app_name,
        "quark_mode": app_settings.quark_adapter_mode,
        "version": "0.1.0",
    }


@app.get("/")
async def root():
    return {
        "name": "StreamWeave",
        "docs": "/docs",
        "health": "/health",
        "quark_adapter_mode": app_settings.quark_adapter_mode,
    }
