"""Playback resolver, mock transfer, locks, failover tests."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import func, select

from adapters.quark.factory import get_quark_adapter, reset_quark_adapter
from adapters.quark.mock import MockQuarkAdapter
from internal.catalog.importer import DemoCatalogImporter
from internal.config.settings import get_settings
from internal.db.models import (
    CopyStatus,
    JobStatus,
    MediaSource,
    PersonalCopy,
    SourceStatus,
    TransferJob,
)
from internal.playback.resolver import PlaybackResolver, ResolveResult
from internal.security.auth import verify_play_token
from internal.transfer.locks import TransferLock
from internal.transfer.service import TransferService
from internal.common.logging import redact_text
from apps.api.routes.playback import _bounded_proxy_range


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

    first = await resolver.resolve("mf_test_001", "TEST_PLAY_TOKEN")
    await session.commit()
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
    assert ready_copy.last_played_at > datetime.now(timezone.utc) - timedelta(minutes=1)

    resolver.invalidate_playback_cache("mf_test_001")
    await resolver.resolve("mf_test_001", "TEST_PLAY_TOKEN")
    await session.commit()
    assert playback_url_calls == 2


@pytest.mark.asyncio
async def test_resolver_bad_token(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()
    resolver = PlaybackResolver(session, redis=None, settings=settings)
    result = await resolver.resolve("mf_test_001", "BAD", client_ip="1.1.1.1")
    assert result.status_code == 401


@pytest.mark.asyncio
async def test_invalid_resource(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()
    resolver = PlaybackResolver(session, redis=None, settings=settings)
    result = await resolver.resolve("mf_test_invalid_001", "TEST_PLAY_TOKEN")
    assert result.status_code == 410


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
async def test_proxy_stitches_bounded_ranges_for_ffmpeg(client, monkeypatch):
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
        headers={"User-Agent": "Lavf/61.7.100"},
    )

    assert response.status_code == 200
    assert response.content == b"abcdefghijkl"
    assert response.headers["content-length"] == "12"
    assert "content-range" not in response.headers
    assert [
        request.headers["range"] for request, _ in fake_client.requests
    ] == ["bytes=0-8388607", "bytes=4-11"]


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
    ] == ["bytes=90-8388697", "bytes=90-"]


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
