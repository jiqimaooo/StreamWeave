"""Pytest fixtures using SQLite for isolation."""

from __future__ import annotations

import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Configure env before app import
os.environ["APP_ENV"] = "test"
TEST_ROOT = Path(__file__).resolve().parents[1]
_test_directory = TemporaryDirectory(prefix="streamweave-tests-")
TMP = Path(_test_directory.name)
MEDIA = TMP / "media-library"
CACHE = TMP / "mock-quark-cache"
MEDIA.mkdir(exist_ok=True)
CACHE.mkdir(exist_ok=True)

os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{TMP / 'test.db'}"
os.environ["REDIS_URL"] = "redis://localhost:6379/15"
os.environ["SECRET_KEY"] = "test-only-signing-key-at-least-32-bytes"
os.environ["ENCRYPTION_KEY"] = "0123456789abcdef0123456789abcdef"
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "admin123"
os.environ["PLAY_TOKEN"] = "TEST_PLAY_TOKEN"
os.environ["PUBLIC_API_BASE"] = "http://testserver"
os.environ["MEDIA_LIBRARY_PATH"] = str(MEDIA)
os.environ["MOCK_QUARK_CACHE_PATH"] = str(CACHE)
os.environ["LOGS_PATH"] = str(TMP / "logs")
os.environ["SEED_PATH"] = str(TEST_ROOT / "seed" / "catalog.sample.json")
os.environ["QUARK_ADAPTER_MODE"] = "mock"
os.environ["TRANSFER_WAIT_TIMEOUT"] = "10"
os.environ["TRANSFER_POLL_INTERVAL"] = "0.1"
os.environ["PLAY_URL_CACHE_TTL"] = "60"
os.environ["PLAYBACK_MODE"] = "redirect"
os.environ["PLAYBACK_PROXY_CHUNK_MODE"] = "manual"
os.environ["PLAYBACK_PROXY_CHUNK_SIZE_MB"] = "256"
# Isolate tests from any host .env external-service credentials.
os.environ["EMBY_URL"] = ""
os.environ["EMBY_API_KEY"] = ""
os.environ["EMBY_MOVIE_LIBRARY_ID"] = ""
os.environ["EMBY_TV_LIBRARY_ID"] = ""
os.environ["EMBY_ANIME_LIBRARY_ID"] = ""
os.environ["QUARK_COOKIE"] = ""
os.environ["TMDB_API_KEY"] = ""
os.environ["TMDB_READ_ACCESS_TOKEN"] = ""
os.environ["DOUBAN_USER_ID"] = ""
os.environ["DOUBAN_COOKIE"] = ""
os.environ["OPENLIST_PASSWORD"] = ""
os.environ["OPENLIST_WEBDAV_PASSWORD"] = ""

from internal.config.settings import get_settings

get_settings.cache_clear()

from internal.db.base import Base, reset_engine
from adapters.quark.factory import reset_quark_adapter


@pytest_asyncio.fixture(autouse=True)
async def setup_db():
    from internal.security.rate_limit import _buckets
    _buckets.clear()
    reset_engine()
    reset_quark_adapter()
    get_settings.cache_clear()
    # clean media between tests partially
    settings = get_settings()
    settings.media_library_path.mkdir(parents=True, exist_ok=True)
    settings.mock_quark_cache_path.mkdir(parents=True, exist_ok=True)

    engine = create_async_engine(os.environ["DATABASE_URL"], echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    # Point app engine to same sqlite
    import internal.db.base as db_base

    db_base._engine = engine
    db_base._session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    # Ensure admin
    from internal.db.models import AdminUser
    from internal.security.auth import hash_password
    from sqlalchemy import select

    async with db_base._session_factory() as session:
        r = await session.execute(select(AdminUser).where(AdminUser.username == "admin"))
        if not r.scalar_one_or_none():
            session.add(AdminUser(username="admin", password_hash=hash_password("admin123")))
            await session.commit()

    yield

    await engine.dispose()
    reset_engine()
    reset_quark_adapter()


@pytest_asyncio.fixture
async def client():
    from apps.api.main import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


@pytest_asyncio.fixture
async def auth_headers(client: AsyncClient):
    r = await client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert r.status_code == 200, r.text
    token = r.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


@pytest_asyncio.fixture
async def session():
    from internal.db.base import get_session_factory

    factory = get_session_factory()
    async with factory() as s:
        try:
            yield s
            await s.commit()
        except Exception:
            await s.rollback()
            raise
