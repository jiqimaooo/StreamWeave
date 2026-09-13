"""Runtime configuration, client rotation, login load and schema regressions."""
import asyncio

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from internal.config.settings import get_settings
from internal.db.models import AdminUser, SystemSetting


async def test_business_dependency_reads_saved_configuration(session):
    from apps.api.deps import get_app_settings
    session.add(SystemSetting(key="quark_min_video_size_mb", value="321", is_secret=False))
    session.add(SystemSetting(key="emby_url", value="http://saved-emby:8096", is_secret=False))
    await session.commit()
    effective = await get_app_settings(session)
    assert effective.quark_min_video_size_mb == 321
    assert effective.emby_url == "http://saved-emby:8096"
    assert get_settings().quark_min_video_size_mb != 321


async def test_adapter_rotation_waits_for_inflight_request():
    from adapters.quark.direct import DirectQuarkAdapter
    started, release = asyncio.Event(), asyncio.Event()
    async def respond(request):
        started.set()
        await release.wait()
        return httpx.Response(200, json={"code": 0, "data": []})
    adapter = DirectQuarkAdapter(get_settings(), httpx.MockTransport(respond), authenticated=False)
    request = asyncio.create_task(adapter._request("GET", "/test"))
    await started.wait()
    client = adapter._shared_client
    closing = asyncio.create_task(adapter.aclose())
    await asyncio.sleep(0)
    assert not client.is_closed
    release.set()
    await request
    await closing
    assert client.is_closed
    # A caller retaining old settings may finish its next step without reopening a pool.
    await adapter._request("GET", "/test")
    assert adapter._shared_client is None


async def test_adapter_fingerprint_includes_filter_settings():
    from adapters.quark.factory import get_quark_adapter
    settings = get_settings()
    first = get_quark_adapter(settings)
    second = get_quark_adapter(settings.model_copy(update={"quark_min_video_size_mb": 321}))
    assert first is not second


async def test_lookup_network_error_does_not_confirm_file_deleted():
    from adapters.quark.direct import DirectQuarkAdapter
    async def respond(request):
        raise httpx.ConnectError("test connection failure")
    adapter = DirectQuarkAdapter(get_settings(), httpx.MockTransport(respond), authenticated=False)
    try:
        with pytest.raises(httpx.ConnectError):
            await adapter.get_personal_file(None, "existing-file")
    finally:
        await adapter.aclose()


async def test_login_limit_precedes_password_work(client, monkeypatch):
    import internal.security.rate_limit as limits
    import apps.api.routes.auth as auth
    monkeypatch.setattr(limits, "get_settings", lambda: get_settings().model_copy(update={"rate_limit_per_minute": 2}))
    calls = []
    async def verify(*args):
        calls.append(True)
        return False
    monkeypatch.setattr(auth, "verify_password_async", verify)
    for _ in range(2):
        response = await client.post("/api/v1/auth/login", json={"username": "admin", "password": "wrong"})
        assert response.status_code == 401
    response = await client.post("/api/v1/auth/login", json={"username": "admin", "password": "wrong"})
    assert response.status_code == 429
    assert int(response.headers["Retry-After"]) > 0
    assert len(calls) == 2


async def test_inactive_admin_cannot_receive_token(client, session):
    admin = await session.scalar(select(AdminUser).where(AdminUser.username == "admin"))
    admin.is_active = False
    await session.commit()
    response = await client.post("/api/v1/auth/login", json={"username": "admin", "password": "admin123"})
    assert response.status_code == 401


async def test_password_hash_does_not_block_event_loop(monkeypatch):
    import threading
    from internal.security import auth
    from internal.security.rate_limit import verify_password_async
    entered, release = threading.Event(), threading.Event()
    def verify(*args):
        entered.set()
        release.wait(2)
        return True
    monkeypatch.setattr(auth, "verify_password", verify)
    task = asyncio.create_task(verify_password_async("test", "hash"))
    try:
        async with asyncio.timeout(1):
            while not entered.is_set():
                await asyncio.sleep(0.005)
        assert not task.done()
    finally:
        release.set()
    assert await task


async def test_migration_is_explicit_repeatable_and_preserves_data(tmp_path):
    from internal.db.migrate import upgrade_database, check_schema
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'versioned.db'}")
    try:
        with pytest.raises(RuntimeError, match="migration required"):
            await check_schema(engine)
        await upgrade_database(engine)
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO system_settings (key,value,is_secret) VALUES ('saved','keep',false)"))
        await upgrade_database(engine)
        await check_schema(engine)
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT value FROM system_settings WHERE key='saved'")) == "keep"
            columns = await conn.run_sync(lambda c: {x['name'] for x in inspect(c).get_columns('task_states')})
            assert {'run_owner','heartbeat_at','lease_expires_at'} <= columns
    finally:
        await engine.dispose()


async def test_precise_emby_activity_does_not_block_another_title():
    from internal.emby.client import EmbyClient
    settings = get_settings().model_copy(update={"emby_url": "http://emby", "emby_api_key": "test"})
    async def respond(request):
        return httpx.Response(200, json=[{"NowPlayingItem": {"Path": "/media/STRM/电影/other.strm"}}])
    client = EmbyClient(settings, transport=httpx.MockTransport(respond))
    assert await client.has_active_playback()
    assert not await client.has_active_playback({"STRM/电影/target.strm"})
    assert await client.has_active_playback({"STRM/电影/other.strm"})


async def test_health_reader_blocks_cleanup_activity():
    from internal.playback.activity import media_read_activity
    from internal.common.leases import ActivityLease
    observer = ActivityLease(None, "playback:active:probe-file", allow_local=True)
    async with media_read_activity("probe-file", get_settings()):
        assert await observer.is_locked()
    assert not await observer.is_locked()


async def test_generation_failure_does_not_delete_previously_published_files(session, monkeypatch):
    from internal.catalog.importer import DemoCatalogImporter
    from internal.generator.catalog_generator import CatalogGenerator
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()
    generator = CatalogGenerator(session, settings)
    await generator.generate_all()
    previous = {path: path.read_bytes() for path in generator.strm_root.rglob('*.strm')}
    assert previous
    async def fail(*args, **kwargs):
        raise RuntimeError('simulated publication failure')
    monkeypatch.setattr(generator, '_generate_movie', fail)
    monkeypatch.setattr(generator, '_generate_series', fail)
    result = await generator.generate_all()
    assert result.errors
    assert all(path.exists() and path.read_bytes() == content for path, content in previous.items())


async def test_emby_hot_alias_protects_same_underlying_media(tmp_path):
    from internal.emby.client import EmbyClient
    target = tmp_path / '.strm-links' / 'stable.strm'
    target.parent.mkdir()
    target.write_text('synthetic playback target')
    for relative in ('STRM/电影/target.strm', 'STRM/豆瓣热门电影/hot.strm'):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target)
    settings = get_settings().model_copy(update={"emby_url": "http://emby", "emby_api_key": "test", "media_library_path": tmp_path})
    async def respond(request):
        return httpx.Response(200, json=[{"NowPlayingItem": {"Path": "/media/STRM/豆瓣热门电影/hot.strm"}}])
    client = EmbyClient(settings, transport=httpx.MockTransport(respond))
    assert await client.has_active_playback({"STRM/电影/target.strm"})


async def test_api_lifespan_opens_and_closes_shared_clients(client):
    from apps.api.main import app
    async with app.router.lifespan_context(app):
        response = await client.get('/ready')
        assert response.status_code == 200
        assert response.json()['database'] is True
        playback_client = app.state.playback_http_client
        assert not playback_client.is_closed
    assert playback_client.is_closed


async def test_api_shutdown_closes_remaining_resources_after_client_error(monkeypatch):
    from apps.api import main
    from internal.playback import prewarm
    calls = []
    async def noop(*args):
        pass
    async def record(name):
        calls.append(name)
    class Client:
        async def aclose(self):
            calls.append('playback')
            raise RuntimeError('close failure')
    monkeypatch.setattr(main, 'init_db', noop)
    monkeypatch.setattr(main, 'ensure_admin', noop)
    monkeypatch.setattr(main.playback, 'create_playback_http_client', Client)
    monkeypatch.setattr(main.playback, '_close_client', lambda c: c.aclose())
    monkeypatch.setattr(prewarm, 'shutdown_prewarm_tasks', lambda: record('prewarm'))
    monkeypatch.setattr(main, 'shutdown_quark_adapters', lambda: record('adapter'))
    monkeypatch.setattr(main, 'close_redis_client', lambda: record('redis'))
    monkeypatch.setattr(main, 'close_db', lambda: record('db'))
    with pytest.raises(RuntimeError, match='close failure'):
        async with main.lifespan(main.app):
            pass
    assert calls == ['prewarm', 'playback', 'adapter', 'redis', 'db']
