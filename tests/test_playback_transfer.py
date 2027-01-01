"""Playback resolver, mock transfer, locks, failover tests."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select

from adapters.quark.factory import get_quark_adapter, reset_quark_adapter
from adapters.quark.mock import MockQuarkAdapter
from adapters.quark.base import MediaValidation
from internal.catalog.importer import DemoCatalogImporter
from internal.config.settings import get_settings
from internal.db.models import (
    CopyStatus,
    ItemStatus,
    JobStatus,
    MediaFile,
    MediaSource,
    PersonalCopy,
    PlaybackLog,
    SourceStatus,
    SystemEvent,
    TransferJob,
)
from internal.playback.resolver import PlaybackResolver, ResolveResult
from internal.security.auth import verify_play_token
from internal.transfer.locks import TransferLock
from internal.transfer.service import TransferService
from internal.common.logging import redact_text
from apps.api.routes.playback import (
    _PlaybackMediaProfile,
    _auto_proxy_chunk_size_mb,
    _bounded_proxy_range,
    _is_supported_proxy_range,
    _parallel_segment_size,
    _shift_range_for_prefix,
)


@pytest.mark.asyncio
async def test_play_token():
    assert verify_play_token("TEST_PLAY_TOKEN")
    assert not verify_play_token("wrong")
    assert not verify_play_token(None)


@pytest.mark.asyncio
async def test_mock_transfer_and_reuse(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()

    reset_quark_adapter()
    svc = TransferService(session, redis=None, settings=settings)
    copy1, job1, err1 = await svc.ensure_transferred("mf_test_001", wait=True)
    await session.commit()
    assert err1 is None
    assert copy1 is not None
    assert job1 is not None
    assert job1.status == JobStatus.success

    # Second call should reuse without new transfer
    copy2, job2, err2 = await svc.ensure_transferred("mf_test_001", wait=True)
    await session.commit()
    assert err2 is None
    assert copy2 is not None
    assert copy2.quark_file_id == copy1.quark_file_id
    assert job2 is None


@pytest.mark.asyncio
async def test_transfer_rejects_invalid_media_header_and_invalidates_source(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()

    service = TransferService(session, redis=None, settings=settings)

    async def invalid_header(ctx, file_id, filename=None):
        return MediaValidation("invalid", "视频文件实际以 PNG 图片头开始")

    service.adapter.validate_personal_file = invalid_header
    copy, job, error = await service.ensure_transferred("mf_test_001", wait=True)
    await session.commit()

    source = await session.get(MediaSource, "ms_demo_001_primary")
    assert copy is None
    assert job is not None and job.status == JobStatus.failed
    assert error is not None and error.startswith("invalid_media_header:")
    assert source is not None and source.status == SourceStatus.invalid
    ready_count = await session.scalar(
        select(func.count())
        .select_from(PersonalCopy)
        .where(
            PersonalCopy.media_file_id == "mf_test_001",
            PersonalCopy.status == CopyStatus.ready,
        )
    )
    assert ready_count == 0


@pytest.mark.asyncio
async def test_delete_copy_and_retransfer(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()
    svc = TransferService(session, redis=None, settings=settings)
    copy1, _, _ = await svc.ensure_transferred("mf_test_001", wait=True)
    await session.commit()
    assert copy1

    adapter = get_quark_adapter(settings)
    await adapter.delete_personal_file(None, copy1.quark_file_id)
    await session.delete(copy1)
    await session.commit()

    copy2, job2, err = await svc.ensure_transferred("mf_test_001", wait=True)
    await session.commit()
    assert err is None
    assert copy2 is not None
    assert job2 is not None
    assert copy2.quark_file_id != copy1.quark_file_id


@pytest.mark.asyncio
async def test_missing_copy_retransfers_then_reuses_new_ready_copy(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()
    service = TransferService(session, redis=None, settings=settings)
    old_copy, _, _ = await service.ensure_transferred("mf_test_001", wait=True)
    assert old_copy is not None
    old_copy.status = CopyStatus.missing
    await session.commit()

    new_copy, new_job, error = await service.ensure_transferred(
        "mf_test_001", wait=True
    )
    await session.commit()
    assert error is None
    assert new_copy is not None and new_job is not None
    assert new_copy.id != old_copy.id

    reused, reused_job, error = await service.ensure_transferred(
        "mf_test_001", wait=True
    )
    assert error is None
    assert reused is not None and reused.id == new_copy.id
    assert reused_job is None


@pytest.mark.asyncio
async def test_failover_to_backup_source(session):
    """mf_test_002 has invalid primary + available backup."""
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()
    svc = TransferService(session, redis=None, settings=settings)
    copy, job, err = await svc.ensure_transferred("mf_test_002", wait=True)
    await session.commit()
    assert err is None
    assert copy is not None
    assert job is not None
    # Should have used backup source
    assert job.source_id == "ms_demo_002_backup"


@pytest.mark.asyncio
async def test_resolver_302(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()
    resolver = PlaybackResolver(session, redis=None, settings=settings)
    result = await resolver.resolve("mf_test_001", "TEST_PLAY_TOKEN", client_ip="127.0.0.1")
    await session.commit()
    assert result.status_code == 302
    assert result.location
    assert "/api/v1/mock-quark/stream/" in result.location


@pytest.mark.asyncio
async def test_proxy_resolver_reuses_and_invalidates_playback_session(session):
    settings = get_settings().model_copy(
        update={"playback_mode": "proxy", "play_url_cache_ttl": 240}
    )
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()

    playback_cache = {}
    resolver = PlaybackResolver(
        session,
        redis=None,
        settings=settings,
        playback_cache=playback_cache,
    )
    original_get_playback_url = resolver.adapter.get_playback_url
    playback_url_calls = 0

    async def counted_get_playback_url(ctx, file_id):
        nonlocal playback_url_calls
        playback_url_calls += 1
        return await original_get_playback_url(ctx, file_id)

    resolver.adapter.get_playback_url = counted_get_playback_url
    original_get_personal_file = resolver.adapter.get_personal_file
    original_validate_personal_file = resolver.adapter.validate_personal_file
    personal_file_calls = 0
    validation_calls = 0

    async def counted_get_personal_file(ctx, file_id):
        nonlocal personal_file_calls
        personal_file_calls += 1
        return await original_get_personal_file(ctx, file_id)

    async def counted_validate_personal_file(ctx, file_id, filename=None):
        nonlocal validation_calls
        validation_calls += 1
        return await original_validate_personal_file(
            ctx,
            file_id,
            filename=filename,
        )

    resolver.adapter.get_personal_file = counted_get_personal_file
    resolver.adapter.validate_personal_file = counted_validate_personal_file

    first = await resolver.resolve("mf_test_001", "TEST_PLAY_TOKEN")
    await session.commit()
    remote_calls_after_first = (personal_file_calls, validation_calls)
    ready_copy = (
        await session.execute(
            select(PersonalCopy).where(
                PersonalCopy.media_file_id == "mf_test_001",
                PersonalCopy.status == CopyStatus.ready,
            )
        )
    ).scalar_one()
    ready_copy.last_played_at = datetime.now(timezone.utc) - timedelta(hours=3)
    await session.commit()
    second = await resolver.resolve("mf_test_001", "TEST_PLAY_TOKEN")
    await session.commit()

    assert first.location == second.location
    assert second.mode == "proxy"
    assert playback_url_calls == 1
    assert (personal_file_calls, validation_calls) == remote_calls_after_first
    assert ready_copy.last_played_at > datetime.now(timezone.utc) - timedelta(minutes=1)

    resolver.invalidate_playback_cache("mf_test_001")
    await resolver.resolve("mf_test_001", "TEST_PLAY_TOKEN")
    await session.commit()
    assert playback_url_calls == 2


@pytest.mark.asyncio
async def test_proxy_cache_does_not_bypass_invalid_media_file(session):
    settings = get_settings().model_copy(
        update={"playback_mode": "proxy", "play_url_cache_ttl": 240}
    )
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()

    playback_cache = {}
    resolver = PlaybackResolver(
        session,
        redis=None,
        settings=settings,
        playback_cache=playback_cache,
    )
    first = await resolver.resolve("mf_test_001", "TEST_PLAY_TOKEN")
    await session.commit()
    assert first.status_code == 302
    assert "mf_test_001" in playback_cache

    media_file = await session.get(MediaFile, "mf_test_001")
    media_file.status = ItemStatus.invalid
    await session.commit()

    second = await resolver.resolve("mf_test_001", "TEST_PLAY_TOKEN")

    assert second.status_code == 410
    assert "mf_test_001" not in playback_cache


@pytest.mark.asyncio
async def test_resolver_bad_token(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()
    resolver = PlaybackResolver(session, redis=None, settings=settings)
    result = await resolver.resolve("mf_test_001", "BAD", client_ip="1.1.1.1")
    assert result.status_code == 401
    assert await session.scalar(select(func.count()).select_from(PlaybackLog)) == 0
    assert await session.scalar(select(func.count()).select_from(SystemEvent)) == 0


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("token", [None, "BAD"])
async def test_unauthenticated_playback_does_not_resolve_or_write_logs(
    client, session, monkeypatch, method, token,
):
    from apps.api.routes import playback

    async def unexpected_resolution(*args, **kwargs):
        pytest.fail("Unauthenticated playback must be rejected before resolution")

    monkeypatch.setattr(playback, "_play_response", unexpected_resolution)
    response = await client.request(
        method, "/api/v1/play/nonexistent-file", params={"token": token} if token else {},
    )
    assert response.status_code == 401
    assert await session.scalar(select(func.count()).select_from(PlaybackLog)) == 0
    assert await session.scalar(select(func.count()).select_from(SystemEvent)) == 0


@pytest.mark.asyncio
async def test_invalid_resource(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()
    resolver = PlaybackResolver(session, redis=None, settings=settings)
    result = await resolver.resolve("mf_test_invalid_001", "TEST_PLAY_TOKEN")
    assert result.status_code == 410
    assert await session.scalar(select(func.count()).select_from(PlaybackLog)) == 1
    assert await session.scalar(select(func.count()).select_from(SystemEvent)) == 1


@pytest.mark.asyncio
async def test_transfer_lock_prevents_duplicate():
    lock = TransferLock(redis=None)
    assert await lock.acquire("mf_x", ttl=5)
    assert not await lock.acquire("mf_x", ttl=5)
    await lock.release("mf_x")
    assert await lock.acquire("mf_x", ttl=5)


@pytest.mark.asyncio
async def test_concurrent_transfer_single_job(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()

    async def run_one():
        # each needs own session ideally; use sequential lock test via shared service session carefully
        from internal.db.base import get_session_factory

        factory = get_session_factory()
        async with factory() as s:
            svc = TransferService(s, redis=None, settings=settings)
            copy, job, err = await svc.ensure_transferred("mf_test_tv_s01e01", wait=True)
            await s.commit()
            return copy.quark_file_id if copy else None, err

    results = await asyncio.gather(run_one(), run_one(), run_one())
    ids = {r[0] for r in results if r[0]}
    assert len(ids) == 1
    assert all(r[1] is None for r in results)

    copies = await session.scalar(
        select(func.count())
        .select_from(PersonalCopy)
        .where(
            PersonalCopy.media_file_id == "mf_test_tv_s01e01",
            PersonalCopy.status == CopyStatus.ready,
        )
    )
    jobs = await session.scalar(
        select(func.count())
        .select_from(TransferJob)
        .where(TransferJob.media_file_id == "mf_test_tv_s01e01")
    )
    assert copies == 1
    assert jobs == 1


@pytest.mark.asyncio
async def test_proxy_reuses_client_and_forwards_range(client, monkeypatch):
    class FakeUpstream:
        status_code = 206
        headers = {
            "accept-ranges": "bytes",
            "content-length": "4",
            "content-range": "bytes 8-11/100",
            "content-type": "video/mp4",
        }

        async def aiter_raw(self):
            yield b"data"

        async def aclose(self):
            return None

    class FakePlaybackClient:
        def __init__(self):
            self.requests = []

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            self.requests.append((request, stream))
            return FakeUpstream()

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        return ResolveResult(
            status_code=302,
            location="https://download.example/video",
            mode="proxy",
            upstream_headers={"Cookie": "private-cookie"},
        )

    fake_client = FakePlaybackClient()
    from apps.api.main import app

    monkeypatch.setattr(app.state, "playback_http_client", fake_client, raising=False)
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)

    for _ in range(2):
        response = await client.get(
            "/api/v1/play/mf-range",
            params={"token": "TEST_PLAY_TOKEN"},
            headers={"Range": "bytes=8-11"},
        )
        assert response.status_code == 206
        assert response.content == b"data"
        assert response.headers["content-range"] == "bytes 8-11/100"

    assert len(fake_client.requests) == 2
    assert all(stream for _, stream in fake_client.requests)
    assert all(request.headers["range"] == "bytes=8-11" for request, _ in fake_client.requests)
    assert all(request.headers["cookie"] == "private-cookie" for request, _ in fake_client.requests)


@pytest.mark.asyncio
async def test_proxy_refreshes_url_after_initial_upstream_timeout(client, monkeypatch):
    resolve_calls = 0

    class FakeUpstream:
        status_code = 206
        headers = {
            "accept-ranges": "bytes",
            "content-length": "4",
            "content-range": "bytes 0-3/100",
            "content-type": "video/mp4",
        }

        async def aiter_raw(self):
            yield b"data"

        async def aclose(self):
            return None

    class FakePlaybackClient:
        def __init__(self):
            self.requests = []

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            self.requests.append(str(request.url))
            if str(request.url).endswith("/old"):
                raise httpx.ReadTimeout("upstream timed out", request=request)
            return FakeUpstream()

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        nonlocal resolve_calls
        resolve_calls += 1
        suffix = "old" if resolve_calls == 1 else "new"
        return ResolveResult(
            status_code=302,
            location=f"https://download.example/{suffix}",
            mode="proxy",
        )

    fake_client = FakePlaybackClient()
    from apps.api.main import app

    monkeypatch.setattr(app.state, "playback_http_client", fake_client, raising=False)
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)

    response = await client.get(
        "/api/v1/play/mf-timeout-refresh",
        params={"token": "TEST_PLAY_TOKEN"},
        headers={"Range": "bytes=0-3"},
    )

    assert response.status_code == 206
    assert response.content == b"data"
    assert resolve_calls == 2
    assert fake_client.requests == [
        "https://download.example/old",
        "https://download.example/new",
    ]


@pytest.mark.asyncio
async def test_proxy_rebuilds_poisoned_client_after_pool_timeout(client, monkeypatch):
    class FakeUpstream:
        status_code = 206
        headers = {
            "accept-ranges": "bytes",
            "content-length": "4",
            "content-range": "bytes 0-3/100",
            "content-type": "video/mp4",
        }

        async def aiter_raw(self):
            yield b"data"

        async def aclose(self):
            return None

    class FakePlaybackClient:
        def __init__(self, *, poison=False):
            self.poison = poison
            self.closed = False

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            if self.poison:
                raise httpx.PoolTimeout("playback pool exhausted", request=request)
            return FakeUpstream()

        async def aclose(self):
            self.closed = True

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        return ResolveResult(
            status_code=302,
            location="https://download.example/video",
            mode="proxy",
        )

    poisoned = FakePlaybackClient(poison=True)
    replacement = FakePlaybackClient()
    from apps.api.main import app
    from apps.api.routes import playback

    monkeypatch.setattr(app.state, "playback_http_client", poisoned, raising=False)
    monkeypatch.setattr(playback, "create_playback_http_client", lambda: replacement)
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)

    response = await client.get(
        "/api/v1/play/mf-pool-recovery",
        params={"token": "TEST_PLAY_TOKEN"},
        headers={"Range": "bytes=0-3"},
    )

    assert response.status_code == 206
    assert response.content == b"data"
    assert poisoned.closed is True
    assert app.state.playback_http_client is replacement


@pytest.mark.asyncio
async def test_pool_reset_drains_active_response_before_closing_old_client(monkeypatch):
    class FakeClient:
        def __init__(self):
            self.closed = False

        async def aclose(self):
            self.closed = True

    class FakeResponse:
        async def aclose(self):
            return None

    from apps.api.routes import playback

    old = FakeClient()
    replacement = FakeClient()
    state = SimpleNamespace(
        playback_http_client=old,
        playback_http_client_lock=asyncio.Lock(),
        playback_http_client_responses={},
        playback_http_client_inflight=[],
        playback_http_client_retired=[],
    )
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    response = FakeResponse()
    playback._track_playback_response(request, response, old)
    monkeypatch.setattr(playback, "create_playback_http_client", lambda: replacement)

    await playback._reset_playback_http_client(request, old)

    assert state.playback_http_client is replacement
    assert old.closed is False
    assert old in state.playback_http_client_retired

    await playback._close_upstream(response)

    assert old.closed is True
    assert state.playback_http_client_retired == []


@pytest.mark.asyncio
async def test_parallel_pool_reset_keeps_delayed_old_response_on_old_generation(
    client,
    monkeypatch,
):
    payload = b"0123456789ab"
    replacement_started = asyncio.Event()
    first_closed = asyncio.Event()

    class FakeUpstream:
        status_code = 206

        def __init__(self, start, end, *, wait_for_first_close=False):
            self.start = start
            self.end = end
            self.wait_for_first_close = wait_for_first_close
            self.saw_client_closed = False
            self.owner = None
            self.headers = {
                "content-length": str(end - start + 1),
                "content-range": f"bytes {start}-{end}/{len(payload)}",
                "content-type": "video/mp4",
            }

        async def aiter_raw(self):
            if self.start == 0:
                await replacement_started.wait()
            if self.wait_for_first_close:
                await first_closed.wait()
                self.saw_client_closed = self.owner.closed
            yield payload[self.start : self.end + 1]

        async def aclose(self):
            if self.start == 0:
                first_closed.set()

    delayed_response = FakeUpstream(8, 11, wait_for_first_close=True)

    class OldPlaybackClient:
        def __init__(self):
            self.closed = False

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            value = request.headers["range"]
            if value == "bytes=0-3":
                response = FakeUpstream(0, 3)
                response.owner = self
                return response
            if value == "bytes=4-7":
                raise httpx.PoolTimeout(
                    "playback pool exhausted",
                    request=request,
                )
            await replacement_started.wait()
            delayed_response.owner = self
            return delayed_response

        async def aclose(self):
            self.closed = True

    class ReplacementPlaybackClient:
        def __init__(self):
            self.closed = False

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            start, end = (
                int(part)
                for part in request.headers["range"].removeprefix("bytes=").split("-")
            )
            replacement_started.set()
            response = FakeUpstream(start, end)
            response.owner = self
            return response

        async def aclose(self):
            self.closed = True

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        return ResolveResult(
            status_code=302,
            location="https://download.example/video",
            mode="proxy",
            upstream_headers={},
        )

    old = OldPlaybackClient()
    replacement = ReplacementPlaybackClient()
    from apps.api.main import app
    from apps.api.routes import playback

    monkeypatch.setattr(app.state, "playback_http_client", old, raising=False)
    monkeypatch.setattr(playback, "create_playback_http_client", lambda: replacement)
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)
    monkeypatch.setattr(playback, "_PARALLEL_SEGMENT_SIZE", 4)
    monkeypatch.setattr(playback, "_PARALLEL_CONNECTIONS", 3)

    response = await client.get(
        "/api/v1/play/mf-pool-generation",
        params={"token": "TEST_PLAY_TOKEN"},
        headers={"Range": "bytes=0-11"},
    )

    assert response.status_code == 206
    assert response.content == payload
    assert delayed_response.saw_client_closed is False
    assert old.closed is True
    assert app.state.playback_http_client is replacement


@pytest.mark.asyncio
async def test_proxy_skips_a_recoverable_prefix_without_exposing_it(client, monkeypatch):
    class FakeUpstream:
        status_code = 206
        headers = {
            "accept-ranges": "bytes",
            "content-length": "4",
            "content-range": "bytes 8-11/108",
            "content-type": "video/x-matroska",
        }

        async def aiter_raw(self):
            yield b"\x1a\x45\xdf\xa3"

        async def aclose(self):
            return None

    class FakePlaybackClient:
        def __init__(self):
            self.requests = []

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            self.requests.append((request, stream))
            return FakeUpstream()

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        return ResolveResult(
            status_code=302,
            location="https://download.example/video",
            mode="proxy",
            prefix_bytes=8,
        )

    fake_client = FakePlaybackClient()
    from apps.api.main import app

    monkeypatch.setattr(app.state, "playback_http_client", fake_client, raising=False)
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)

    response = await client.get(
        "/api/v1/play/mf-range",
        params={"token": "TEST_PLAY_TOKEN"},
        headers={"Range": "bytes=0-3"},
    )

    assert response.status_code == 206
    assert response.content == b"\x1a\x45\xdf\xa3"
    assert response.headers["content-range"] == "bytes 0-3/100"
    assert fake_client.requests[0][0].headers["range"] == "bytes=8-11"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "request_headers",
        "expected_status",
        "expected_content_range",
        "expected_content",
        "expected_ranges",
    ),
    [
        (
            {"User-Agent": "Lavf/61.7.100"},
            200,
            None,
            b"abcdefghijkl",
            ["bytes=0-8388607", "bytes=4-11"],
        ),
        (
            {"User-Agent": "Emby/4.9", "Range": "bytes=0-"},
            206,
            "bytes 0-11/12",
            b"abcdefghijkl",
            ["bytes=0-8388607", "bytes=4-11"],
        ),
        (
            {"User-Agent": "Lavf/61.7.100", "Range": "bytes=0-3"},
            206,
            "bytes 0-3/12",
            b"abcd",
            ["bytes=0-3"],
        ),
    ],
)
async def test_proxy_stitches_open_ended_ranges(
    client,
    monkeypatch,
    request_headers,
    expected_status,
    expected_content_range,
    expected_content,
    expected_ranges,
):
    class FakeUpstream:
        status_code = 206

        def __init__(self, start, end, total, data):
            self.headers = {
                "accept-ranges": "bytes",
                "content-length": str(len(data)),
                "content-range": f"bytes {start}-{end}/{total}",
                "content-type": "video/x-matroska",
            }
            self.data = data

        async def aiter_raw(self):
            yield self.data

        async def aclose(self):
            return None

    class FakePlaybackClient:
        def __init__(self):
            self.requests = []

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            self.requests.append((request, stream))
            if len(self.requests) == 1:
                return FakeUpstream(0, 3, 12, b"abcd")
            return FakeUpstream(4, 11, 12, b"efghijkl")

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        return ResolveResult(
            status_code=302,
            location="https://download.example/video",
            mode="proxy",
            upstream_headers={"Cookie": "private-cookie"},
        )

    fake_client = FakePlaybackClient()
    from apps.api.main import app

    monkeypatch.setattr(app.state, "playback_http_client", fake_client, raising=False)
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)

    response = await client.get(
        "/api/v1/play/mf-ffmpeg",
        params={"token": "TEST_PLAY_TOKEN"},
        headers=request_headers,
    )

    assert response.status_code == expected_status
    assert response.content == expected_content
    assert response.headers["content-length"] == str(len(expected_content))
    if expected_content_range is None:
        assert "content-range" not in response.headers
    else:
        assert response.headers["content-range"] == expected_content_range
    assert [
        request.headers["range"] for request, _ in fake_client.requests
    ] == expected_ranges


@pytest.mark.asyncio
async def test_proxy_retries_open_ended_range_when_cdn_ignores_bound(
    client, monkeypatch
):
    class FakeUpstream:
        def __init__(self, status_code, headers, data):
            self.status_code = status_code
            self.headers = headers
            self.data = data

        async def aiter_raw(self):
            yield self.data

        async def aclose(self):
            return None

    class FakePlaybackClient:
        def __init__(self):
            self.requests = []

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            self.requests.append((request, stream))
            if len(self.requests) == 1:
                return FakeUpstream(
                    200,
                    {
                        "accept-ranges": "bytes",
                        "content-length": "100",
                        "content-type": "video/mp4",
                    },
                    b"ignored-range",
                )
            return FakeUpstream(
                206,
                {
                    "accept-ranges": "bytes",
                    "content-length": "10",
                    "content-range": "bytes 90-99/100",
                    "content-type": "video/mp4",
                },
                b"moov-bytes",
            )

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        return ResolveResult(
            status_code=302,
            location="https://download.example/video",
            mode="proxy",
            upstream_headers={"Cookie": "private-cookie"},
        )

    fake_client = FakePlaybackClient()
    from apps.api.main import app

    monkeypatch.setattr(app.state, "playback_http_client", fake_client, raising=False)
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)

    response = await client.get(
        "/api/v1/play/mf-tail-probe",
        params={"token": "TEST_PLAY_TOKEN"},
        headers={"Range": "bytes=90-", "User-Agent": "Emby/4.9"},
    )

    assert response.status_code == 206
    assert response.content == b"moov-bytes"
    assert response.headers["content-range"] == "bytes 90-99/100"
    assert [
        request.headers["range"] for request, _ in fake_client.requests
    ] == ["bytes=90-8388697", "bytes=90-99"]


@pytest.mark.asyncio
async def test_proxy_caps_oversized_upstream_range(client, monkeypatch):
    class FakeUpstream:
        status_code = 206
        headers = {
            "accept-ranges": "bytes",
            "content-length": "10",
            "content-range": "bytes 0-9/100",
            "content-type": "video/mp4",
        }

        async def aiter_raw(self):
            yield b"abcdefghij"

        async def aclose(self):
            return None

    class FakePlaybackClient:
        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            return FakeUpstream()

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        return ResolveResult(
            status_code=302,
            location="https://download.example/video",
            mode="proxy",
            upstream_headers={},
        )

    from apps.api.main import app

    monkeypatch.setattr(
        app.state,
        "playback_http_client",
        FakePlaybackClient(),
        raising=False,
    )
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)

    response = await client.get(
        "/api/v1/play/mf-oversized-range",
        params={"token": "TEST_PLAY_TOKEN"},
        headers={"Range": "bytes=0-3"},
    )

    assert response.status_code == 206
    assert response.content == b"abcd"
    assert response.headers["content-length"] == "4"
    assert response.headers["content-range"] == "bytes 0-3/100"


@pytest.mark.asyncio
async def test_proxy_auto_mode_changes_actual_upstream_range(client, monkeypatch):
    class FakeUpstream:
        status_code = 206
        headers = {
            "accept-ranges": "bytes",
            "content-length": "4",
            "content-range": "bytes 0-3/36042261831",
            "content-type": "video/mp4",
        }

        async def aiter_raw(self):
            yield b"data"

        async def aclose(self):
            return None

    class FakePlaybackClient:
        def __init__(self):
            self.request = None

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            self.request = request
            return FakeUpstream()

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        return ResolveResult(
            status_code=302,
            location="https://download.example/video",
            mode="proxy",
            upstream_headers={},
        )

    async def fake_settings(db):
        return get_settings().model_copy(
            update={
                "playback_proxy_chunk_mode": "auto",
                "playback_proxy_chunk_size_mb": 64,
            }
        )

    async def fake_profile(db, media_file_id):
        return _PlaybackMediaProfile(36_042_261_831, 8_437)

    fake_client = FakePlaybackClient()
    from apps.api.main import app
    from apps.api.routes import playback

    monkeypatch.setattr(app.state, "playback_http_client", fake_client, raising=False)
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)
    monkeypatch.setattr(playback, "get_effective_settings", fake_settings)
    monkeypatch.setattr(playback, "_playback_media_profile", fake_profile)
    monkeypatch.setattr(playback, "_PARALLEL_SEGMENT_SIZE", 512 * 1024 * 1024)

    response = await client.get(
        "/api/v1/play/mf-auto",
        params={"token": "TEST_PLAY_TOKEN"},
    )

    assert response.status_code == 206
    assert response.content == b"data"
    assert fake_client.request.headers["range"] == "bytes=0-268435455"


def test_small_player_ranges_use_smaller_parallel_segments():
    mib = 1024 * 1024

    assert _parallel_segment_size(4 * mib) == 1 * mib
    assert _parallel_segment_size(16 * mib) == 1 * mib
    assert _parallel_segment_size(16 * mib + 1) == 8 * mib


@pytest.mark.asyncio
async def test_proxy_downloads_large_range_in_order_with_four_connections(
    client, monkeypatch
):
    payload = b"0123456789abcdef"

    class FakeUpstream:
        status_code = 206

        def __init__(self, owner, start, end):
            self.owner = owner
            self.start = start
            self.end = end
            self.headers = {
                "accept-ranges": "bytes",
                "content-length": str(end - start + 1),
                "content-range": f"bytes {start}-{end}/{len(payload)}",
                "content-type": "video/mp4",
            }

        async def aiter_raw(self):
            self.owner.active += 1
            self.owner.max_active = max(
                self.owner.max_active,
                self.owner.active,
            )
            try:
                await asyncio.sleep(0.02)
                yield payload[self.start : self.end + 1]
            finally:
                self.owner.active -= 1

        async def aclose(self):
            return None

    class FakePlaybackClient:
        def __init__(self):
            self.requests = []
            self.active = 0
            self.max_active = 0

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            self.requests.append((request, stream))
            match = request.headers["range"].removeprefix("bytes=").split("-")
            return FakeUpstream(self, int(match[0]), int(match[1]))

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        return ResolveResult(
            status_code=302,
            location="https://download.example/video",
            mode="proxy",
            upstream_headers={},
        )

    fake_client = FakePlaybackClient()
    from apps.api.main import app
    from apps.api.routes import playback

    monkeypatch.setattr(app.state, "playback_http_client", fake_client, raising=False)
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)
    monkeypatch.setattr(playback, "_PARALLEL_SEGMENT_SIZE", 4)
    monkeypatch.setattr(playback, "_PARALLEL_CONNECTIONS", 4)
    monkeypatch.setattr(playback, "_PROXY_YIELD_SIZE", 2)

    response = await client.get(
        "/api/v1/play/mf-parallel",
        params={"token": "TEST_PLAY_TOKEN"},
        headers={"Range": "bytes=0-15"},
    )

    assert response.status_code == 206
    assert response.content == payload
    assert response.headers["content-length"] == "16"
    assert response.headers["content-range"] == "bytes 0-15/16"
    assert fake_client.max_active == 4
    assert [
        request.headers["range"] for request, _ in fake_client.requests
    ] == ["bytes=0-3", "bytes=4-7", "bytes=8-11", "bytes=12-15"]


@pytest.mark.asyncio
async def test_proxy_retries_short_parallel_segment(client, monkeypatch):
    payload = b"0123456789ab"

    class FakeUpstream:
        status_code = 206

        def __init__(self, start, end, body):
            self.body = body
            self.headers = {
                "content-length": str(end - start + 1),
                "content-range": f"bytes {start}-{end}/{len(payload)}",
                "content-type": "video/mp4",
            }

        async def aiter_raw(self):
            yield self.body

        async def aclose(self):
            return None

    class FakePlaybackClient:
        def __init__(self):
            self.attempts = {}

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            value = request.headers["range"]
            self.attempts[value] = self.attempts.get(value, 0) + 1
            start, end = (
                int(part) for part in value.removeprefix("bytes=").split("-")
            )
            body = payload[start : end + 1]
            if value == "bytes=4-7" and self.attempts[value] == 1:
                body = body[:2]
            return FakeUpstream(start, end, body)

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        return ResolveResult(
            status_code=302,
            location="https://download.example/video",
            mode="proxy",
            upstream_headers={},
        )

    fake_client = FakePlaybackClient()
    from apps.api.main import app
    from apps.api.routes import playback

    monkeypatch.setattr(app.state, "playback_http_client", fake_client, raising=False)
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)
    monkeypatch.setattr(playback, "_PARALLEL_SEGMENT_SIZE", 4)
    monkeypatch.setattr(playback, "_PARALLEL_CONNECTIONS", 4)

    response = await client.get(
        "/api/v1/play/mf-parallel-retry",
        params={"token": "TEST_PLAY_TOKEN"},
        headers={"Range": "bytes=0-11"},
    )

    assert response.status_code == 206
    assert response.content == payload
    assert fake_client.attempts["bytes=4-7"] == 2


@pytest.mark.asyncio
async def test_proxy_allows_slow_parallel_segment_that_keeps_making_progress(
    client,
    monkeypatch,
):
    payload = b"01234567"

    class FakeUpstream:
        status_code = 206

        def __init__(self, start, end):
            self.start = start
            self.end = end
            self.headers = {
                "content-length": str(end - start + 1),
                "content-range": f"bytes {start}-{end}/{len(payload)}",
                "content-type": "video/mp4",
            }

        async def aiter_raw(self):
            body = payload[self.start : self.end + 1]
            if self.start == 0:
                yield body
                return
            for value in body:
                await asyncio.sleep(0.01)
                yield bytes([value])

        async def aclose(self):
            return None

    class FakePlaybackClient:
        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            start, end = (
                int(part)
                for part in request.headers["range"].removeprefix("bytes=").split("-")
            )
            return FakeUpstream(start, end)

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        return ResolveResult(
            status_code=302,
            location="https://download.example/video",
            mode="proxy",
            upstream_headers={},
        )

    from apps.api.main import app
    from apps.api.routes import playback

    monkeypatch.setattr(
        app.state,
        "playback_http_client",
        FakePlaybackClient(),
        raising=False,
    )
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)
    monkeypatch.setattr(playback, "_PARALLEL_SEGMENT_SIZE", 4)
    monkeypatch.setattr(playback, "_PARALLEL_CONNECTIONS", 2)
    monkeypatch.setattr(playback, "_PARALLEL_SEGMENT_TIMEOUT_SECONDS", 0.02)

    response = await client.get(
        "/api/v1/play/mf-slow-progress",
        params={"token": "TEST_PLAY_TOKEN"},
        headers={"Range": "bytes=0-7"},
    )

    assert response.status_code == 206
    assert response.content == payload


@pytest.mark.asyncio
async def test_proxy_resumes_first_segment_after_partial_read_error(
    client, monkeypatch
):
    payload = b"01234567"

    class FakeUpstream:
        status_code = 206

        def __init__(self, start, end, fail_after_prefix=False):
            self.start = start
            self.end = end
            self.fail_after_prefix = fail_after_prefix
            self.headers = {
                "content-length": str(end - start + 1),
                "content-range": f"bytes {start}-{end}/{len(payload)}",
                "content-type": "video/mp4",
            }

        async def aiter_raw(self):
            body = payload[self.start : self.end + 1]
            if self.fail_after_prefix:
                yield body[:2]
                raise httpx.ReadError(
                    "connection interrupted",
                    request=httpx.Request("GET", "https://download.example/video"),
                )
            yield body

        async def aclose(self):
            return None

    class FakePlaybackClient:
        def __init__(self):
            self.requests = []
            self.failed_first = False

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            value = request.headers["range"]
            self.requests.append(value)
            start, end = (
                int(part) for part in value.removeprefix("bytes=").split("-")
            )
            fail = value == "bytes=0-3" and not self.failed_first
            self.failed_first = self.failed_first or fail
            return FakeUpstream(start, end, fail_after_prefix=fail)

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        return ResolveResult(
            status_code=302,
            location="https://download.example/video",
            mode="proxy",
            upstream_headers={},
        )

    fake_client = FakePlaybackClient()
    from apps.api.main import app
    from apps.api.routes import playback

    monkeypatch.setattr(app.state, "playback_http_client", fake_client, raising=False)
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)
    monkeypatch.setattr(playback, "_PARALLEL_SEGMENT_SIZE", 4)
    monkeypatch.setattr(playback, "_PARALLEL_CONNECTIONS", 4)

    response = await client.get(
        "/api/v1/play/mf-parallel-first-retry",
        params={"token": "TEST_PLAY_TOKEN"},
        headers={"Range": "bytes=0-7"},
    )

    assert response.status_code == 206
    assert response.content == payload
    assert "bytes=2-3" in fake_client.requests


@pytest.mark.asyncio
async def test_proxy_refreshes_expired_url_once_and_resumes_parallel_range(
    client, monkeypatch
):
    payload = b"0123456789abcdef"
    resolve_calls = 0

    class FakeUpstream:
        def __init__(self, status_code, start=0, end=0):
            self.status_code = status_code
            self.start = start
            self.end = end
            self.headers = {}
            if status_code == 206:
                self.headers = {
                    "content-length": str(end - start + 1),
                    "content-range": f"bytes {start}-{end}/{len(payload)}",
                    "content-type": "video/mp4",
                }

        async def aiter_raw(self):
            if self.status_code == 206:
                yield payload[self.start : self.end + 1]

        async def aclose(self):
            return None

    class FakePlaybackClient:
        def __init__(self):
            self.requests = []

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            value = request.headers["range"]
            start, end = (
                int(part) for part in value.removeprefix("bytes=").split("-")
            )
            location = str(request.url)
            self.requests.append((location, value))
            if location.endswith("/old") and start > 0:
                return FakeUpstream(403)
            return FakeUpstream(206, start, end)

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        nonlocal resolve_calls
        resolve_calls += 1
        suffix = "old" if resolve_calls == 1 else "new"
        return ResolveResult(
            status_code=302,
            location=f"https://download.example/{suffix}",
            mode="proxy",
            upstream_headers={},
        )

    fake_client = FakePlaybackClient()
    from apps.api.main import app
    from apps.api.routes import playback

    monkeypatch.setattr(app.state, "playback_http_client", fake_client, raising=False)
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)
    monkeypatch.setattr(
        PlaybackResolver,
        "invalidate_playback_cache",
        lambda self, media_file_id, **kwargs: None,
    )
    monkeypatch.setattr(playback, "_PARALLEL_SEGMENT_SIZE", 4)
    monkeypatch.setattr(playback, "_PARALLEL_CONNECTIONS", 4)

    response = await client.get(
        "/api/v1/play/mf-parallel-refresh",
        params={"token": "TEST_PLAY_TOKEN"},
        headers={"Range": "bytes=0-15"},
    )

    assert response.status_code == 206
    assert response.content == payload
    assert resolve_calls == 2
    assert ("https://download.example/new", "bytes=4-7") in fake_client.requests


@pytest.mark.asyncio
async def test_proxy_stops_when_refreshed_url_is_still_expired(client, monkeypatch):
    payload = b"01234567"
    resolve_calls = 0

    class FakeUpstream:
        def __init__(self, status_code, start=0, end=0):
            self.status_code = status_code
            self.start = start
            self.end = end
            self.headers = {}
            if status_code == 206:
                self.headers = {
                    "content-length": str(end - start + 1),
                    "content-range": f"bytes {start}-{end}/{len(payload)}",
                    "content-type": "video/mp4",
                }

        async def aiter_raw(self):
            if self.status_code == 206:
                yield payload[self.start : self.end + 1]

        async def aclose(self):
            return None

    class FakePlaybackClient:
        def __init__(self):
            self.requests = []

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            value = request.headers["range"]
            start, end = (
                int(part) for part in value.removeprefix("bytes=").split("-")
            )
            self.requests.append((str(request.url), value))
            if start > 0:
                return FakeUpstream(403)
            return FakeUpstream(206, start, end)

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        nonlocal resolve_calls
        resolve_calls += 1
        return ResolveResult(
            status_code=302,
            location=f"https://download.example/url-{resolve_calls}",
            mode="proxy",
            upstream_headers={},
        )

    fake_client = FakePlaybackClient()
    from apps.api.main import app
    from apps.api.routes import playback

    monkeypatch.setattr(app.state, "playback_http_client", fake_client, raising=False)
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)
    monkeypatch.setattr(
        PlaybackResolver,
        "invalidate_playback_cache",
        lambda self, media_file_id, **kwargs: None,
    )
    monkeypatch.setattr(playback, "_PARALLEL_SEGMENT_SIZE", 4)
    monkeypatch.setattr(playback, "_PARALLEL_CONNECTIONS", 4)

    response = await client.get(
        "/api/v1/play/mf-parallel-refresh-fails",
        params={"token": "TEST_PLAY_TOKEN"},
        headers={"Range": "bytes=0-7"},
    )

    assert response.status_code == 206
    assert response.content == payload[:4]
    assert resolve_calls == 2
    assert fake_client.requests.count(
        ("https://download.example/url-2", "bytes=4-7")
    ) == 1


@pytest.mark.asyncio
async def test_proxy_times_out_waiting_for_initial_upstream_headers(
    client, monkeypatch
):
    class FakePlaybackClient:
        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            await asyncio.sleep(1)
            raise AssertionError("the response-header timeout should cancel this wait")

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        return ResolveResult(
            status_code=302,
            location="https://download.example/video",
            mode="proxy",
            upstream_headers={},
        )

    from apps.api.main import app
    from apps.api.routes import playback

    monkeypatch.setattr(
        app.state,
        "playback_http_client",
        FakePlaybackClient(),
        raising=False,
    )
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)
    monkeypatch.setattr(playback, "_PARALLEL_SEGMENT_TIMEOUT_SECONDS", 0.01)

    response = await client.get(
        "/api/v1/play/mf-initial-timeout",
        params={"token": "TEST_PLAY_TOKEN"},
        headers={"Range": "bytes=0-3"},
    )

    assert response.status_code == 502
    assert response.json()["detail"] == "上游视频源暂时不可用，请稍后重试"


@pytest.mark.asyncio
async def test_proxy_head_uses_one_byte_get_without_streaming_body(
    client, monkeypatch
):
    class FakeUpstream:
        status_code = 206
        headers = {
            "accept-ranges": "bytes",
            "content-length": "1",
            "content-range": "bytes 0-0/100",
            "content-type": "video/mp4",
        }
        iterated = False
        closed = False

        async def aiter_raw(self):
            self.iterated = True
            yield b"x"

        async def aclose(self):
            self.closed = True

    class FakePlaybackClient:
        def __init__(self):
            self.requests = []
            self.upstream = FakeUpstream()

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            self.requests.append((request, stream))
            return self.upstream

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        return ResolveResult(
            status_code=302,
            location="https://download.example/video",
            mode="proxy",
            upstream_headers={},
        )

    fake_client = FakePlaybackClient()
    from apps.api.main import app

    monkeypatch.setattr(app.state, "playback_http_client", fake_client, raising=False)
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)

    response = await client.head(
        "/api/v1/play/mf-head",
        params={"token": "TEST_PLAY_TOKEN"},
    )

    assert response.status_code == 200
    assert response.headers["content-length"] == "100"
    assert "content-range" not in response.headers
    assert response.content == b""
    assert fake_client.requests[0][0].method == "GET"
    assert fake_client.requests[0][0].headers["range"] == "bytes=0-0"
    assert fake_client.upstream.iterated is False
    assert fake_client.upstream.closed is True


@pytest.mark.asyncio
async def test_proxy_rejects_multi_range_without_opening_upstream(
    client, monkeypatch
):
    class FakePlaybackClient:
        def __init__(self):
            self.send_count = 0

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            self.send_count += 1
            raise AssertionError("invalid ranges must not reach the CDN")

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        return ResolveResult(
            status_code=302,
            location="https://download.example/video",
            mode="proxy",
            upstream_headers={},
        )

    fake_client = FakePlaybackClient()
    from apps.api.main import app

    monkeypatch.setattr(app.state, "playback_http_client", fake_client, raising=False)
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)

    response = await client.get(
        "/api/v1/play/mf-multi-range",
        params={"token": "TEST_PLAY_TOKEN"},
        headers={"Range": "bytes=0-1,8-9"},
    )

    assert response.status_code == 416
    assert fake_client.send_count == 0


@pytest.mark.asyncio
async def test_proxy_rejects_suffix_when_cdn_ignores_range(client, monkeypatch):
    class FakeUpstream:
        status_code = 200
        headers = {
            "accept-ranges": "bytes",
            "content-length": "100",
            "content-type": "video/mp4",
        }
        iterated = False

        async def aiter_raw(self):
            self.iterated = True
            yield b"must-not-stream"

        async def aclose(self):
            return None

    class FakePlaybackClient:
        def __init__(self):
            self.request = None
            self.upstream = FakeUpstream()

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            self.request = request
            return self.upstream

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        return ResolveResult(
            status_code=302,
            location="https://download.example/video",
            mode="proxy",
            upstream_headers={},
        )

    fake_client = FakePlaybackClient()
    from apps.api.main import app

    monkeypatch.setattr(app.state, "playback_http_client", fake_client, raising=False)
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)

    response = await client.get(
        "/api/v1/play/mf-suffix",
        params={"token": "TEST_PLAY_TOKEN"},
        headers={"Range": "bytes=-9999999999"},
    )

    assert response.status_code == 502
    assert fake_client.request.headers["range"] == "bytes=-268435456"
    assert fake_client.upstream.iterated is False


@pytest.mark.asyncio
async def test_proxy_rejects_declared_range_with_short_content_length(
    client, monkeypatch
):
    class FakeUpstream:
        status_code = 206
        headers = {
            "content-length": "2",
            "content-range": "bytes 0-3/100",
            "content-type": "video/mp4",
        }

        async def aiter_raw(self):
            yield b"ab"

        async def aclose(self):
            return None

    class FakePlaybackClient:
        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            return FakeUpstream()

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        return ResolveResult(
            status_code=302,
            location="https://download.example/video",
            mode="proxy",
            upstream_headers={},
        )

    from apps.api.main import app

    monkeypatch.setattr(
        app.state,
        "playback_http_client",
        FakePlaybackClient(),
        raising=False,
    )
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)

    response = await client.get(
        "/api/v1/play/mf-short-range",
        params={"token": "TEST_PLAY_TOKEN"},
        headers={"Range": "bytes=0-3"},
    )

    assert response.status_code == 502


@pytest.mark.asyncio
async def test_proxy_probe_does_not_skip_after_short_chunk(client, monkeypatch):
    class FakeUpstream:
        status_code = 206
        headers = {
            "content-length": "4",
            "content-range": "bytes 0-3/12",
            "content-type": "video/mp4",
        }

        async def aiter_raw(self):
            yield b"ab"

        async def aclose(self):
            return None

    class FakePlaybackClient:
        def __init__(self):
            self.requests = []

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            self.requests.append(request)
            return FakeUpstream()

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        return ResolveResult(
            status_code=302,
            location="https://download.example/video",
            mode="proxy",
            upstream_headers={},
        )

    fake_client = FakePlaybackClient()
    from apps.api.main import app

    monkeypatch.setattr(app.state, "playback_http_client", fake_client, raising=False)
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)

    response = await client.get(
        "/api/v1/play/mf-short-probe",
        params={"token": "TEST_PLAY_TOKEN"},
        headers={"User-Agent": "ffprobe/7.0"},
    )

    assert response.content == b"ab"
    assert len(fake_client.requests) == 1


@pytest.mark.asyncio
async def test_proxy_refreshes_download_session_after_auth_rejection(
    client, monkeypatch
):
    class FakeUpstream:
        def __init__(self, status_code):
            self.status_code = status_code
            self.headers = (
                {
                    "accept-ranges": "bytes",
                    "content-length": "4",
                    "content-range": "bytes 0-3/100",
                    "content-type": "video/mp4",
                }
                if status_code == 206
                else {}
            )

        async def aiter_raw(self):
            if self.status_code == 206:
                yield b"data"

        async def aclose(self):
            return None

    class FakePlaybackClient:
        def __init__(self):
            self.requests = []

        def build_request(self, method, url, headers=None):
            return httpx.Request(method, url, headers=headers)

        async def send(self, request, stream=False):
            self.requests.append((request, stream))
            status = 403 if len(self.requests) == 1 else 206
            return FakeUpstream(status)

    resolve_calls = 0

    async def fake_resolve(self, media_file_id, token, client_ip=None):
        nonlocal resolve_calls
        resolve_calls += 1
        return ResolveResult(
            status_code=302,
            location=f"https://download.example/video-{resolve_calls}",
            mode="proxy",
            upstream_headers={"Cookie": f"download-session-{resolve_calls}"},
        )

    fake_client = FakePlaybackClient()
    from apps.api.main import app

    monkeypatch.setattr(app.state, "playback_http_client", fake_client, raising=False)
    monkeypatch.setattr(PlaybackResolver, "resolve", fake_resolve)

    response = await client.get(
        "/api/v1/play/mf-refresh",
        params={"token": "TEST_PLAY_TOKEN"},
        headers={"Range": "bytes=0-3"},
    )

    assert response.status_code == 206
    assert response.content == b"data"
    assert resolve_calls == 2
    assert len(fake_client.requests) == 2
    assert fake_client.requests[0][0].headers["cookie"] == "download-session-1"
    assert fake_client.requests[1][0].headers["cookie"] == "download-session-2"


def test_proxy_bounds_unbounded_ranges():
    chunk_size = 64 * 1024 * 1024
    assert _bounded_proxy_range(None, chunk_size) == "bytes=0-67108863"
    assert (
        _bounded_proxy_range("bytes=1048576-", chunk_size)
        == "bytes=1048576-68157439"
    )
    assert _bounded_proxy_range("bytes=8-11", chunk_size) == "bytes=8-11"
    assert _bounded_proxy_range("bytes=-1024", chunk_size) == "bytes=-1024"
    assert _bounded_proxy_range("bytes=0-1,8-9", chunk_size) == "bytes=0-1,8-9"
    assert _bounded_proxy_range("bytes=0-9999999999", chunk_size) == (
        "bytes=0-67108863"
    )
    assert _bounded_proxy_range("bytes=-9999999999", chunk_size) == (
        "bytes=-67108864"
    )
    assert _bounded_proxy_range(None, chunk_size, 100) == "bytes=0-99"
    assert _bounded_proxy_range("bytes=90-", chunk_size, 100) == "bytes=90-99"


def test_proxy_prefix_range_translation_keeps_suffix_ranges_at_the_end():
    assert _shift_range_for_prefix("bytes=0-63", 8) == "bytes=8-71"
    assert _shift_range_for_prefix("bytes=10-", 8) == "bytes=18-"
    assert _shift_range_for_prefix("bytes=-1024", 8) == "bytes=-1024"


@pytest.mark.parametrize(
    ("value", "supported"),
    [
        (None, True),
        ("bytes=0-", True),
        ("bytes=0-9", True),
        ("bytes=-1024", True),
        ("bytes=-0", False),
        ("bytes=9-8", False),
        ("bytes=0-1,8-9", False),
        ("items=0-9", False),
    ],
)
def test_proxy_accepts_only_single_byte_ranges(value, supported):
    assert _is_supported_proxy_range(value) is supported


@pytest.mark.parametrize(
    ("profile", "fallback_mb", "expected_mb"),
    [
        (_PlaybackMediaProfile(1 * 1024**3, 120 * 60), 256, 64),
        (_PlaybackMediaProfile(12 * 1024**3, 120 * 60), 256, 128),
        (_PlaybackMediaProfile(36_042_261_831, 8_437), 64, 256),
        (_PlaybackMediaProfile(122_353_433_549, 228 * 60), 256, 512),
        (_PlaybackMediaProfile(), 256, 256),
        (_PlaybackMediaProfile(), 32, 64),
    ],
)
def test_auto_proxy_chunk_size_uses_bitrate_buckets(
    profile, fallback_mb, expected_mb
):
    assert _auto_proxy_chunk_size_mb(profile, fallback_mb) == expected_mb


def test_log_redaction():
    raw = (
        "cookie=secretvalue&token=abc123&stoken=share-secret "
        "password=hunter2 Authorization: Bearer eyJhbGciOi"
    )
    red = redact_text(raw)
    assert "secretvalue" not in red
    assert "hunter2" not in red
    assert "eyJhbGciOi" not in red
    assert "share-secret" not in red
    assert "REDACTED" in red or "***" in red


@pytest.mark.asyncio
async def test_api_play(client, auth_headers, session):
    await DemoCatalogImporter(session, get_settings().seed_path).import_data()
    await session.commit()

    play = await client.get(
        "/api/v1/play/mf_test_001",
        params={"token": "TEST_PLAY_TOKEN"},
        follow_redirects=False,
    )
    assert play.status_code == 302
    assert "location" in play.headers

    # second play still 302
    play2 = await client.get(
        "/api/v1/play/mf_test_001",
        params={"token": "TEST_PLAY_TOKEN"},
        follow_redirects=False,
    )
    assert play2.status_code == 302

    jobs = (
        await session.execute(
            select(TransferJob).where(TransferJob.media_file_id == "mf_test_001")
        )
    ).scalars().all()
    assert any(job.status == JobStatus.success for job in jobs)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/v1/catalog/search-status"),
        ("get", "/api/v1/catalog/preview-demo"),
        ("post", "/api/v1/catalog/import-demo"),
        ("delete", "/api/v1/catalog/demo"),
        ("post", "/api/v1/catalog/import-json"),
        ("post", "/api/v1/catalog/import-json-file"),
    ],
)
@pytest.mark.asyncio
async def test_legacy_catalog_import_endpoints_removed(
    client, auth_headers, method, path
):
    response = await getattr(client, method)(path, headers=auth_headers)
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_emby_client_unconfigured():
    from internal.emby.client import EmbyClient
    from internal.config.settings import get_settings

    s = get_settings()
    s.emby_api_key = ""
    client = EmbyClient(s)
    st = await client.test_connection()
    assert st.ok is False
    ref = await client.refresh_library()
    assert ref["ok"] is False


@pytest.mark.asyncio
async def test_cached_playback_session_is_bound_to_ready_copy_identity(session):
    settings = get_settings().model_copy(update={"playback_mode": "proxy"})
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()
    cache = {}
    resolver = PlaybackResolver(session, settings=settings, playback_cache=cache)
    original = resolver.adapter.get_playback_url
    calls = []
    async def playback_url(ctx, file_id):
        calls.append(file_id)
        return await original(ctx, file_id)
    resolver.adapter.get_playback_url = playback_url
    assert (await resolver.resolve("mf_test_001", "TEST_PLAY_TOKEN")).status_code == 302
    await session.commit()
    old = (await session.execute(select(PersonalCopy).where(
        PersonalCopy.media_file_id == "mf_test_001", PersonalCopy.status == CopyStatus.ready,
    ))).scalar_one()
    old.status = CopyStatus.missing
    await session.flush()
    replacement = PersonalCopy(media_file_id=old.media_file_id, source_id=old.source_id,
                               quark_file_id=old.quark_file_id, quark_path=old.quark_path,
                               fingerprint=old.fingerprint, file_size=old.file_size,
                               status=CopyStatus.ready)
    session.add(replacement)
    await session.commit()
    assert (await resolver.resolve("mf_test_001", "TEST_PLAY_TOKEN")).status_code == 302
    assert len(calls) == 2
    assert cache["mf_test_001"].copy_version[0] == replacement.id


@pytest.mark.asyncio
async def test_transfer_renews_across_remote_waits_without_database_transaction(session, monkeypatch):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()
    service = TransferService(session, settings=settings)
    acquire = service.lock.acquire
    async def short_lease(media_id, ttl=120):
        return await acquire(media_id, ttl=0.09)
    monkeypatch.setattr(service.lock, "acquire", short_lease)
    calls = []
    for method in ("transfer", "get_transfer_status", "get_personal_file", "validate_personal_file"):
        original = getattr(service.adapter, method)
        async def remote(*args, _method=method, _original=original, **kwargs):
            assert not session.in_transaction(), f"{_method} held a transaction"
            calls.append(_method)
            await asyncio.sleep(0.1)
            competitor = TransferLock(None)
            assert not await competitor.acquire("mf_test_001", ttl=0.09)
            return await _original(*args, **kwargs)
        monkeypatch.setattr(service.adapter, method, remote)
    copy, job, error = await service.ensure_transferred("mf_test_001")
    assert error is None and copy is not None and job.status == JobStatus.success
    assert "transfer" in calls and "get_personal_file" in calls
    assert not await service.lock.is_locked("mf_test_001")


@pytest.mark.asyncio
async def test_cdn_403_validation_does_not_delete_copy_or_invalidate_source(session, monkeypatch):
    from unittest.mock import AsyncMock
    from adapters.quark.base import PlaybackURL
    from adapters.quark.direct import DirectQuarkAdapter
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()
    service = TransferService(session, settings=settings)
    direct = DirectQuarkAdapter(settings.model_copy(update={"quark_cookie": "synthetic-cookie"}),
                                transport=httpx.MockTransport(lambda request: httpx.Response(403)))
    monkeypatch.setattr(direct, "get_playback_url", AsyncMock(return_value=PlaybackURL(
        "https://example.invalid/expired-playback", headers={},
    )))
    monkeypatch.setattr(service.adapter, "validate_personal_file", direct.validate_personal_file)
    delete = AsyncMock()
    monkeypatch.setattr(service.adapter, "delete_personal_file", delete)
    try:
        copy, job, error = await service.ensure_transferred("mf_test_001")
        assert error is None and copy is not None and copy.status == CopyStatus.ready
        assert job.status == JobStatus.success
        source = await session.get(MediaSource, copy.source_id)
        assert source.status == SourceStatus.available
        delete.assert_not_awaited()
    finally:
        await direct.aclose()
