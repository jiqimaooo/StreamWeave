"""Comprehensive regression tests for fixes audited from DeepSeek 代码审查.md."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select, text

from internal.config.settings import Settings, get_settings, warn_unknown_env_keys
from internal.db.models import (
    AdminUser,
    CatalogTarget,
    CatalogTargetStatus,
    CopyStatus,
    DoubanWishBinding,
    DoubanWishItem,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    PersonalCopy,
    SearchSourceChannel,
    SourceStatus,
    TaskState,
    WatchlistEntry,
)


# ---------------------------------------------------------------------------
# C1, M6, M26: Emby Proxy path safety, bounded pagination dedup, path coverage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c1_emby_proxy_blocks_double_slash_and_absolute_paths():
    from apps.emby_proxy.main import (
        _build_upstream_url,
        _is_safe_upstream_path,
        create_app,
    )

    assert _is_safe_upstream_path("/emby/Users/u1/Items")
    assert not _is_safe_upstream_path("//bypass/emby/Users/u1/Items")
    assert not _is_safe_upstream_path("http://redis:6379/")
    assert not _is_safe_upstream_path("/emby/a\r\nb")
    assert not _is_safe_upstream_path("relative/path")

    base = httpx.URL("http://emby.test:8096/sub")
    built = _build_upstream_url(base, "/emby/Items", query_params=[("Limit", "10")])
    assert str(built) == "http://emby.test:8096/sub/emby/Items?Limit=10"
    with pytest.raises(ValueError):
        _build_upstream_url(base, "//evil.host/emby/Items")

    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, text="ok")

    app = create_app(
        upstream_url="http://emby.test:8096",
        transport=httpx.MockTransport(handler),
    )
    async def _raw_asgi_get(path: str, raw_path: bytes) -> int:
        status_holder: list[int] = []
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": raw_path,
            "query_string": b"",
            "headers": [(b"host", b"proxy.test")],
            "client": ("127.0.0.1", 12345),
            "server": ("proxy.test", 80),
        }

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                status_holder.append(message["status"])

        await app(scope, receive, send)
        return status_holder[0]

    async with app.router.lifespan_context(app):
        assert (
            await _raw_asgi_get(
                "//bypass/emby/Users/u1/Items/col_wish_admin",
                b"//bypass/emby/Users/u1/Items/col_wish_admin",
            )
            == 400
        )
        assert await _raw_asgi_get("/http://redis:6379/", b"/http://redis:6379/") == 400
        assert await _raw_asgi_get("http://redis:6379/", b"http://redis:6379/") == 404
        assert not called


@pytest.mark.asyncio
async def test_m6_and_m26_emby_proxy_paginated_dedup_and_extended_paths():
    from apps.emby_proxy.main import create_app, should_deduplicate_request

    assert should_deduplicate_request(
        "GET", "/emby/Items", [("UserId", "u1"), ("Filters", "IsResumable")]
    )
    assert should_deduplicate_request(
        "GET", "/Users/u1/Items/Latest", [("Filters", "IsResumable")]
    )
    assert not should_deduplicate_request(
        "GET", "/Users/u1/Items/Latest", [("ParentId", "lib1"), ("Filters", "IsResumable")]
    )

    upstream_items = [
        {"Id": "m1_top", "Type": "Movie", "Name": "Top 1. 片1", "ProviderIds": {"Tmdb": "1"}, "Path": "/media/STRM/豆瓣电影Top250/001/a.strm"},
        {"Id": "m1_main", "Type": "Movie", "Name": "片1", "ProviderIds": {"Tmdb": "1"}, "Path": "/media/STRM/电影/a.strm"},
        {"Id": "m2", "Type": "Movie", "Name": "片2", "ProviderIds": {"Tmdb": "2"}, "Path": "/media/STRM/电影/b.strm"},
        {"Id": "m3", "Type": "Movie", "Name": "片3", "ProviderIds": {"Tmdb": "3"}, "Path": "/media/STRM/电影/c.strm"},
        {"Id": "m4", "Type": "Movie", "Name": "片4", "ProviderIds": {"Tmdb": "4"}, "Path": "/media/STRM/电影/d.strm"},
    ]
    seen_starts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_starts.append(request.url.params.get("StartIndex", ""))
        return httpx.Response(
            200,
            json={"Items": upstream_items, "TotalRecordCount": len(upstream_items)},
        )

    app = create_app(
        upstream_url="http://emby.test:8096",
        transport=httpx.MockTransport(handler),
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://proxy.test",
        ) as client:
            r = await client.get(
                "/emby/Users/u1/Items/Resume",
                params={"StartIndex": "2", "Limit": "2"},
            )
            assert r.status_code == 200
            data = r.json()
            assert seen_starts == ["0"]
            assert [it["Id"] for it in data["Items"]] == ["m3", "m4"]
            assert data["TotalRecordCount"] == 4
            assert data["StartIndex"] == 2


# ---------------------------------------------------------------------------
# H1, L2, M1, M3, M4, M12: Mock stream auth/range, scoped play token, redaction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_h1_and_l2_mock_stream_requires_signature_blocks_glob_and_fixes_ranges(client):
    from adapters.quark.base import Source
    from adapters.quark.factory import get_quark_adapter
    from internal.security.auth import create_mock_stream_signature

    settings = get_settings()
    adapter = get_quark_adapter(settings)
    tx = await adapter.transfer(
        None, Source(share_id="S1", filename="range_demo.mp4", media_file_id="mf_rng"), "/cache"
    )
    file_id = tx.target_file_id
    assert file_id

    # Missing signature -> 401
    r_no_sig = await client.get(f"/api/v1/mock-quark/stream/{file_id}")
    assert r_no_sig.status_code == 401

    # Glob wildcard even with valid signature for "*" -> 404 (rejected by strict regex)
    secret = f"{settings.secret_key}:{settings.play_token}"
    exp_star, sig_star = create_mock_stream_signature("*", secret=secret)
    r_glob = await client.get(
        "/api/v1/mock-quark/stream/*", params={"exp": str(exp_star), "sig": sig_star}
    )
    assert r_glob.status_code == 404

    # Signed playback URL from adapter works with normal, suffix, and invalid ranges
    play = await adapter.get_playback_url(None, file_id)
    rel_url = play.url.split(adapter.public_api_base, 1)[1]
    full_resp = await client.get(rel_url)
    assert full_resp.status_code == 200
    body = full_resp.content
    assert len(body) > 20

    # Suffix range bytes=-10 returns last 10 bytes (not first 10)
    suffix_resp = await client.get(rel_url, headers={"Range": "bytes=-10"})
    assert suffix_resp.status_code == 206
    assert suffix_resp.content == body[-10:]
    assert suffix_resp.headers["content-range"] == f"bytes {len(body)-10}-{len(body)-1}/{len(body)}"

    # Out-of-bounds and reversed ranges -> 416
    oob_resp = await client.get(rel_url, headers={"Range": "bytes=999999999-"})
    assert oob_resp.status_code == 416
    assert oob_resp.headers["content-range"] == f"bytes */{len(body)}"

    rev_resp = await client.get(rel_url, headers={"Range": "bytes=10-3"})
    assert rev_resp.status_code == 416


def test_m1_scoped_play_token_and_backward_compatibility(session):
    from internal.generator.catalog_generator import CatalogGenerator
    from internal.security.auth import create_scoped_play_token, verify_play_token

    settings = get_settings()
    gen = CatalogGenerator(session, settings)
    url = gen._play_url("mf_scoped_1")
    token = url.split("?token=", 1)[1]
    assert token != settings.play_token
    assert token == create_scoped_play_token("mf_scoped_1", play_token=settings.play_token)
    assert verify_play_token(token, media_file_id="mf_scoped_1")
    assert not verify_play_token(token, media_file_id="mf_other_2")
    # Master play_token still accepted during migration
    assert verify_play_token(settings.play_token, media_file_id="mf_scoped_1")


@pytest.mark.asyncio
async def test_m3_login_runs_dummy_bcrypt_for_unknown_user(client, monkeypatch):
    from apps.api.routes import auth as auth_route

    calls: list[str] = []

    async def fake_verify(plain: str, hashed: str) -> bool:
        calls.append(hashed)
        return False

    monkeypatch.setattr(auth_route, "verify_password_async", fake_verify)
    resp = await client.post(
        "/api/v1/auth/login",
        json={"username": "definitely-nonexistent-user", "password": "wrong"},
    )
    assert resp.status_code == 401
    assert len(calls) == 1
    assert calls[0] == auth_route._DUMMY_PASSWORD_HASH


def test_m4_and_m12_redacts_poster_sig_and_oss_s3_credentials():
    from internal.common.logging import REDACTED, format_exception_safe, redact_text

    samples = [
        "/api/v1/media/items/item-1/poster?w=card&v=1234&sig=0123456789abcdef01234567",
        "https://cdn.example/video.mkv?OSSAccessKeyId=LTAI5tSecretKey&Expires=123&Signature=sigVal123",
        "https://cdn.example/video.mkv?x-oss-access-key-id=LTAI5tSecret2&x-oss-signature=ossSig456",
        "https://s3.example/video.mkv?X-Amz-Credential=AKIASECRET/20270101&X-Amz-Signature=amzSig789",
    ]
    for raw in samples:
        out = redact_text(raw)
        assert REDACTED in out
        for secret in (
            "0123456789abcdef01234567",
            "LTAI5tSecretKey",
            "sigVal123",
            "LTAI5tSecret2",
            "ossSig456",
            "AKIASECRET",
            "amzSig789",
        ):
            assert secret not in out

    req = httpx.Request("GET", "https://cdn.example/file.mkv?OSSAccessKeyId=SECRET&Signature=SIG")
    resp = httpx.Response(403, request=req)
    exc = httpx.HTTPStatusError("403 Forbidden", request=req, response=resp)
    formatted = format_exception_safe(exc)
    assert "SECRET" not in formatted and "SIG" not in formatted
    assert "https://cdn.example/file.mkv" in formatted
    assert "403" in formatted


# ---------------------------------------------------------------------------
# C2, L24, L26, L3 & DoubanWishBinding.last_sync_summary
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c2_douban_wish_incomplete_empty_page_and_two_step_drop_guard(session):
    from internal.discovery.douban import DoubanClient, DoubanWishFetchResult
    from internal.discovery.douban_wish import sync_douban_wish

    # 1. Rexxar returning total=30 with empty interests must NOT be marked complete.
    def empty_rexxar(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"total": 30, "interests": []})

    client = DoubanClient(get_settings(), transport=httpx.MockTransport(empty_rexxar))
    res = await client._fetch_wish_rexxar("123456", cookie="dbcl2=x", limit=500)
    assert res.is_complete_snapshot is False
    assert res.warnings

    # 2. Ghost shortfall within tolerance (48/50 -> gap 2 <= 5% of 50 = 2) is complete.
    def ghost_rexxar(request: httpx.Request) -> httpx.Response:
        qs = request.url.params
        start = int(qs.get("start", "0"))
        if start == 0:
            items = [
                {"subject": {"id": str(1000 + i), "title": f"片{i}", "type": "movie"}}
                for i in range(48)
            ]
            return httpx.Response(200, json={"total": 50, "interests": items})
        return httpx.Response(200, json={"total": 50, "interests": []})

    ghost_client = DoubanClient(get_settings(), transport=httpx.MockTransport(ghost_rexxar))
    ghost_res = await ghost_client._fetch_wish_rexxar("123456", cookie="dbcl2=x", limit=500)
    assert ghost_res.is_complete_snapshot is True

    # 3. Consumer two-step drop guard protects >=5 active items from sudden wipe on 1st sync,
    #    then executes removal when confirmed consecutively on 2nd sync.
    binding = DoubanWishBinding(
        emby_user_id="u_guard",
        emby_user_name="测试用户",
        douban_user_id="123456",
        auto_subscribe=False,
        sync_removals=True,
        last_sync_summary=json.dumps({"ok": True}),
    )
    session.add(binding)
    for i in range(6):
        session.add(
            DoubanWishItem(
                emby_user_id="u_guard",
                douban_user_id="123456",
                douban_id=f"db_{i}",
                title=f"想看片{i}",
                status="active",
                match_status="matched",
                tmdb_id=str(5000 + i),
                media_type=MediaType.movie,
            )
        )
    await session.commit()

    fake_douban = SimpleNamespace(
        user_wish_list=AsyncMock(
            return_value=DoubanWishFetchResult(
                items=[], total=0, channel="rexxar_cookie", is_complete_snapshot=True
            )
        )
    )
    fake_tmdb = SimpleNamespace(configured=True)
    fake_emby = SimpleNamespace(enabled=False)

    first = await sync_douban_wish(
        session,
        get_settings(),
        tmdb=fake_tmdb,
        douban=fake_douban,
        emby=fake_emby,
        emby_user_id="u_guard",
    )
    await session.commit()
    assert first.removed == 0
    assert any("骤降" in w for w in first.warnings)
    still_active = (
        await session.scalars(
            select(DoubanWishItem).where(
                DoubanWishItem.emby_user_id == "u_guard",
                DoubanWishItem.status == "active",
            )
        )
    ).all()
    assert len(still_active) == 6

    second = await sync_douban_wish(
        session,
        get_settings(),
        tmdb=fake_tmdb,
        douban=fake_douban,
        emby=fake_emby,
        emby_user_id="u_guard",
    )
    await session.commit()
    assert second.removed == 6


@pytest.mark.asyncio
async def test_l24_douban_handles_malformed_rating_pic_aka_and_code():
    from internal.discovery.douban import DoubanClient

    def handler(request: httpx.Request) -> httpx.Response:
        if "/subject_collection/" in request.url.path or "/subject/recent_hot/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "total": "not-an-int",
                    "items": [
                        {
                            "id": "123",
                            "title": "测试片",
                            "rating": 8.5,
                            "pic": "https://img.example/flat.jpg",
                        }
                    ],
                },
            )
        if "/rexxar/api/v2/movie/123" in request.url.path:
            return httpx.Response(
                200,
                json={"id": "123", "title": "测试片", "original_title": "Test", "aka": "别名甲 / 别名乙"},
            )
        if "/interests" in request.url.path:
            return httpx.Response(200, json={"code": "rate_limited", "msg": "too fast"})
        return httpx.Response(404)

    client = DoubanClient(get_settings(), transport=httpx.MockTransport(handler))
    hot = await client.hot("movie", limit=5)
    assert len(hot) == 1 and hot[0]["rating"] == 8.5 and hot[0]["poster"] == "https://img.example/flat.jpg"
    aliases = await client.aliases("123", media_type="movie")
    assert aliases == ["Test", "别名甲", "别名乙"]
    with pytest.raises(RuntimeError):
        await client._fetch_wish_rexxar("123456")


@pytest.mark.asyncio
async def test_l3_watchlist_sql_filter_matches_waiting_for_matched_without_item(client, auth_headers, session):
    t1 = CatalogTarget(
        id="t_wait_orphan",
        source="watchlist",
        media_type=MediaType.movie,
        title="100% 特殊_测试片",
        tmdb_id="888001",
        status=CatalogTargetStatus.matched,
        matched_media_item_id=None,
    )
    e1 = WatchlistEntry(id="w_wait_orphan", target_id=t1.id, paused=False)
    session.add_all([t1, e1])
    await session.commit()

    resp = await client.get(
        "/api/v1/watchlist",
        headers=auth_headers,
        params={"status": "waiting", "query": "100% 特殊_"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 1
    assert data["items"][0]["tmdb_id"] == "888001"


# ---------------------------------------------------------------------------
# M7, M8, M9, M10, L6, L7, L8, L9: Quark & Playback reliability
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_m7_transfer_poll_transient_error_does_not_duplicate_save(session):
    from adapters.quark.base import MediaValidation, Source, TransferResult, TransferStatus
    from internal.transfer.service import TransferService

    item = MediaItem(id="mi_m7", media_type=MediaType.movie, title="不重复转存", year=2025)
    mf = MediaFile(id="mf_m7", media_item_id=item.id, filename="demo.mkv", file_size=1024)
    src = MediaSource(
        id="ms_m7",
        media_file_id=mf.id,
        provider="quark",
        share_url="https://pan.quark.cn/s/m7test",
        share_id="m7test",
        share_file_id="fid_m7",
        status=SourceStatus.available,
    )
    session.add_all([item, mf, src])
    await session.commit()

    transfer_calls = 0
    poll_calls = 0

    class FlakyPollAdapter:
        async def find_personal_copy(self, ctx, fp):
            return None

        async def transfer(self, ctx, source: Source, folder: str) -> TransferResult:
            nonlocal transfer_calls
            transfer_calls += 1
            return TransferResult(transfer_id="tx_once", status="pending")

        async def get_transfer_status(self, ctx, transfer_id: str) -> TransferStatus:
            nonlocal poll_calls
            poll_calls += 1
            if poll_calls == 1:
                raise httpx.ReadTimeout("transient poll blip")
            return TransferStatus(
                transfer_id=transfer_id,
                status="success",
                target_file_id="pf_m7",
                target_path="/StreamWeaveCache/demo.mkv",
            )

        async def validate_personal_file(self, ctx, file_id: str, filename=None) -> MediaValidation:
            return MediaValidation("valid", "ok")

    settings = get_settings().model_copy(update={"transfer_poll_interval": 0.05})
    svc = TransferService(session, adapter=FlakyPollAdapter(), settings=settings)
    copy, job, err = await svc.ensure_transferred(mf.id, wait=True)
    assert err is None and copy is not None and copy.quark_file_id == "pf_m7"
    assert transfer_calls == 1
    assert poll_calls == 2


def test_m8_l6_l8_direct_adapter_cache_invalidation_cap_and_cookie_expiry():
    from adapters.quark.direct import DirectQuarkAdapter
    from internal.playback.resolver import PlaybackResolver, _CachedPlaybackSession

    settings = get_settings().model_copy(
        update={"quark_adapter_mode": "direct", "quark_cookie": "base=1"}
    )
    adapter = DirectQuarkAdapter(settings)
    adapter._session_cookies["__puus"] = "live_token"
    adapter._download_cache["quark_fid_1"] = (999999999.0, {"ok": True}, "cookie")

    # M8: PlaybackResolver extracts quark_file_id from cached session and evicts without clearing auth cookies
    cache = {
        "media_uuid_1": _CachedPlaybackSession(
            location="https://cdn.example/1",
            headers={},
            expires_at=999999999.0,
            quark_file_id="quark_fid_1",
        )
    }
    resolver = PlaybackResolver(SimpleNamespace(), settings=settings, playback_cache=cache)
    resolver.adapter = adapter
    resolver.invalidate_playback_cache("media_uuid_1", reset_auth=False)
    assert "quark_fid_1" not in adapter._download_cache
    assert adapter._session_cookies.get("__puus") == "live_token"

    # L8: Set-Cookie Max-Age=0 deletes cookie; cookie jar respects max size
    dummy_req = httpx.Request("GET", "https://drive-pc.quark.cn/1/clouddrive/file/download")
    resp_del = httpx.Response(
        200,
        headers=[
            ("set-cookie", "ephemeral=abc; Path=/"),
            ("set-cookie", "ephemeral=; Max-Age=0; Path=/"),
        ],
        request=dummy_req,
    )
    adapter._record_response_cookies(resp_del)
    assert "ephemeral" not in adapter._session_cookies

    bulk_headers = [("set-cookie", f"c_{i}=v_{i}; Path=/") for i in range(100)]
    adapter._record_response_cookies(httpx.Response(200, headers=bulk_headers, request=dummy_req))
    assert len(adapter._session_cookies) <= adapter._MAX_SESSION_COOKIES
    assert "__puus" in adapter._session_cookies


@pytest.mark.asyncio
async def test_m10_deep_probe_uses_probe_bridge_without_sparse_truncate(monkeypatch):
    from internal.playback import health

    seen_targets: list[str] = []

    async def fake_ffprobe(target, *, intervals=None):
        seen_targets.append(target)
        if intervals is None:
            return {
                "format": {"duration": "3600"},
                "streams": [
                    {
                        "index": 0,
                        "codec_type": "video",
                        "codec_name": "hevc",
                        "avg_frame_rate": "24/1",
                        "r_frame_rate": "24/1",
                    }
                ],
            }
        return {"packets": [{"stream_index": 0, "pts_time": str(i * 0.1)} for i in range(20)]}

    monkeypatch.setattr(health, "_run_ffprobe", fake_ffprobe)
    adapter = SimpleNamespace(
        get_playback_url=AsyncMock(
            return_value=SimpleNamespace(url="https://cdn.example/80gb.mkv", headers={})
        )
    )
    result = await health.deep_probe_personal_file(
        adapter,
        SimpleNamespace(size=80 * 1024**3, file_id="pf_80g"),
        SimpleNamespace(file_size=80 * 1024**3, filename="bluray.mkv"),
    )
    assert result["status"] == "healthy"
    assert all(t.startswith("http://127.0.0.1:") for t in seen_targets)


@pytest.mark.asyncio
async def test_l9_qr_login_redis_error_does_not_delete_session_and_bad_status_handled(monkeypatch):
    from adapters.quark import qr_login

    class FailingRedis:
        async def get(self, key):
            raise ConnectionError("redis down")

        async def delete(self, key):
            raise AssertionError("must not delete on storage error")

    mgr = qr_login.QuarkQRLoginManager()
    monkeypatch.setattr(qr_login, "get_redis_client", AsyncMock(return_value=FailingRedis()))
    res = await mgr.poll_session("missing-from-local")
    assert res.status == "error"
    assert "不可用" in res.message

    def bad_status_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "not-a-number", "message": "weird"})

    mgr2 = qr_login.QuarkQRLoginManager(transport=httpx.MockTransport(bad_status_handler))
    with pytest.raises(RuntimeError, match="获取夸克登录二维码失败"):
        await mgr2.start_session()


# ---------------------------------------------------------------------------
# H2, M13, M14, M15, M17, L14, L16, L17, L18, L19, L20, M25, L29, L30
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_m17_cache_cleanup_fails_closed_on_corrupted_config(session, monkeypatch):
    from apps.worker import main as worker_main
    from internal.monitoring import ensure_task_states

    await ensure_task_states(session)
    state = await session.get(TaskState, "quark_cache_cleanup")
    state.task_config = '{"mode":"time","retention_hours":"abc","playback_grace_hours":2}'
    await session.commit()

    monkeypatch.setattr(
        worker_main,
        "get_quark_adapter",
        lambda _settings: SimpleNamespace(
            __class__=worker_main.DirectQuarkAdapter
        ),
    )
    # Create a real DirectQuarkAdapter instance check via subclass stub
    class StubDirect(worker_main.DirectQuarkAdapter):
        def __init__(self):
            pass

    monkeypatch.setattr(worker_main, "get_quark_adapter", lambda _s: StubDirect())
    result = await worker_main.op_quark_cache_cleanup()
    assert result["status"] == "failed"
    assert "安全中止" in result["phase"]


@pytest.mark.asyncio
async def test_m15_workflow_ignores_bad_json_and_unknown_retry_stage(session):
    from internal.library_maintenance import _run_workflow
    from internal.monitoring import ensure_task_states

    await ensure_task_states(session)
    state = await session.get(TaskState, "tmdb_sync")
    state.result_detail = "{broken json"
    state.run_payload = '{"stage": "nonexistent_stage"}'
    await session.commit()

    op = AsyncMock(return_value={"completed": 1, "total": 1, "success": 1})
    out = await _run_workflow("tmdb_sync", {"synchronize": op})
    assert out["success"] == 1
    assert op.await_count == 1


@pytest.mark.asyncio
async def test_l17_failed_claim_never_requeues_paused_scheduled_task(session, monkeypatch):
    from internal import task_execution
    from internal.common.leases import LeaseUnavailable
    from internal.monitoring import ensure_task_states

    await ensure_task_states(session)
    state = await session.get(TaskState, "tmdb_sync")
    state.paused = True
    state.run_requested = False
    await session.commit()

    class BrokenLease:
        def __init__(self, *args, **kwargs):
            pass

        async def acquire(self):
            raise LeaseUnavailable("redis down")

        async def release(self):
            return None

    monkeypatch.setattr(task_execution, "RedisLease", BrokenLease)
    await task_execution.execute_monitored(
        "tmdb_sync",
        AsyncMock(),
        running=set(),
        handles={},
        allow_disabled=False,
        request_only=False,
    )
    session.expire_all()
    refreshed = await session.get(TaskState, "tmdb_sync")
    assert refreshed.paused is True
    assert refreshed.run_requested is False


@pytest.mark.asyncio
async def test_l14_activity_lease_cleans_up_on_timeout():
    from internal.common.leases import ActivityLease, LeaseUnavailable

    zrem_calls: list[tuple[str, str]] = []

    class TimeoutRedis:
        async def eval(self, *args, **kwargs):
            raise TimeoutError("simulated timeout after ZADD")

        async def zrem(self, key, token):
            zrem_calls.append((key, token))
            return 1

    lease = ActivityLease(TimeoutRedis(), "playback:active:test", ttl=30)
    with pytest.raises(LeaseUnavailable):
        await lease.acquire()
    assert len(zrem_calls) == 1
    assert zrem_calls[0][0] == "playback:active:test"


@pytest.mark.asyncio
async def test_m14_and_l20_feishu_malformed_frame_and_ttl_dedup(monkeypatch):
    from internal.feishu.bot import FeishuBotDispatcher
    from internal.feishu.proto import FRAME_TYPE_CONTROL, Frame, Header, encode_frame
    from internal.feishu.ws_client import FeishuWSClient

    dispatcher = FeishuBotDispatcher()
    now = 1000.0
    monkeypatch.setattr("internal.feishu.bot.time.monotonic", lambda: now)
    assert dispatcher._is_duplicate("evt-1") is False
    assert dispatcher._is_duplicate("evt-1") is True
    now = 1700.0  # > 600s TTL
    assert dispatcher._is_duplicate("evt-1") is False

    # Malformed protobuf frame must be dropped without tearing down WS loop
    pong_frame = encode_frame(
        Frame(seq_id=0, log_id=0, service=1, method=FRAME_TYPE_CONTROL, headers=[Header("type", "pong")])
    )
    stop_event = asyncio.Event()
    frames = [b"\x80\x80\x80\x80\x80\x80\x80\x80\x80\x80\x80", pong_frame]

    class FakeWS:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def recv(self):
            if frames:
                return frames.pop(0)
            stop_event.set()
            await asyncio.sleep(0.05)
            return b""

        async def send(self, data):
            return None

    from internal.feishu import ws_client as ws_mod

    monkeypatch.setattr(
        ws_mod, "fetch_ws_endpoint", AsyncMock(return_value=("wss://fake", 1, {}))
    )
    monkeypatch.setattr(ws_mod.websockets, "connect", lambda *a, **kw: FakeWS())
    client = FeishuWSClient("app", "sec", AsyncMock())
    await client.run_once(stop_event)
    assert client._last_pong_at is not None


def test_l18_warn_unknown_env_keys_ignores_whitelist_and_flags_typos(tmp_path: Path, caplog):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "POSTGRES_USER=streamweave\n"
        "WEB_PORT=3001\n"
        "QUARK_COOKIE_=super-secret-value-never-logged\n",
        encoding="utf-8",
    )
    with caplog.at_level("WARNING"):
        unknown = warn_unknown_env_keys(env_file)
    assert unknown == ["QUARK_COOKIE_"]
    assert "QUARK_COOKIE_" in caplog.text
    assert "QUARK_COOKIE" in caplog.text
    assert "super-secret-value-never-logged" not in caplog.text


@pytest.mark.asyncio
async def test_l19_check_schema_detects_missing_column(tmp_path: Path):
    from sqlalchemy.ext.asyncio import create_async_engine
    from internal.db.migrate import check_schema, upgrade_database

    db_file = tmp_path / "schema_test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    try:
        await upgrade_database(engine)
        await check_schema(engine)
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE douban_wish_bindings"))
        with pytest.raises(RuntimeError, match="missing table 'douban_wish_bindings'"):
            await check_schema(engine)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_l29_importer_deduplicates_episodes_and_isolates_item_failures(session):
    from internal.catalog.importer import import_catalog_payload

    payload = {
        "items": [
            {
                "media_type": "tv",
                "title": "重复集数剧",
                "episodes": [
                    {"season_number": 1, "episode_number": 1, "title": "第1集"},
                    {"season_number": 1, "episode_number": 1, "title": "重复第1集"},
                ],
                "files": [{"season_number": 1, "episode_number": 1, "filename": "S01E01.mkv"}],
            },
            {
                "media_type": "movie",
                # Missing required "title" triggers KeyError inside savepoint
                "files": [{"filename": "broken.mkv"}],
            },
            {
                "media_type": "movie",
                "title": "正常电影",
                "files": [{"filename": "good.mkv"}],
            },
        ]
    }
    res = await import_catalog_payload(session, payload)
    await session.commit()
    assert res.items_created == 2
    assert res.episodes_created == 1
    assert len(res.errors) == 1


def test_l30_health_score_treats_zero_ms_as_fastest_latency():
    from internal.discovery.search_sources import _health_score

    ch_zero = SearchSourceChannel(
        name="fast",
        channel_id="fast",
        fetch_count=10,
        success_count=10,
        quark_links_found=100,
        average_latency_ms=0,
        consecutive_failures=0,
    )
    ch_none = SearchSourceChannel(
        name="unknown",
        channel_id="unknown",
        fetch_count=10,
        success_count=10,
        quark_links_found=100,
        average_latency_ms=None,
        consecutive_failures=0,
    )
    assert _health_score(ch_zero) == 95
    assert _health_score(ch_none) == 80


def test_m25_business_today_uses_asia_shanghai():
    from internal.discovery.tmdb import business_today
    from zoneinfo import ZoneInfo

    expected = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    assert business_today() == expected


@pytest.mark.asyncio
async def test_m11_repair_audit_preserves_file_when_bounded_listing_omits_it_but_single_check_passes(
    session, monkeypatch
):
    from adapters.quark.base import ShareFile
    from internal.playback import repair

    item = MediaItem(
        id="mi_m11",
        media_type=MediaType.movie,
        title="深层目录影片",
        year=2025,
        tmdb_id="777111",
    )
    mf = MediaFile(
        id="mf_m11",
        media_item_id=item.id,
        filename="deep.mkv",
        file_size=2048,
        status=ItemStatus.active,
    )
    src = MediaSource(
        id="ms_m11",
        media_file_id=mf.id,
        provider="quark",
        share_url="https://pan.quark.cn/s/deep1234",
        share_id="deep1234",
        share_file_id="fid_deep_99",
        status=SourceStatus.available,
    )
    session.add_all([item, mf, src])
    await session.commit()

    check_calls: list[str | None] = []

    class BoundedStubAdapter:
        def __init__(self, *args, **kwargs):
            pass

        async def list_share_video_files(self, source, *, max_files=None, max_requests=None):
            assert max_requests == 32
            # Simulated truncation: file fid_deep_99 was deeper than 32 pages
            return [{"fid": "fid_other_1", "file_name": "other.mkv", "size": 100}]

        async def check_share_file(self, ctx, source):
            check_calls.append(source.share_file_id)
            return ShareFile(file_id=source.share_file_id or "", name="deep.mkv", available=True, message="ok")

        async def aclose(self):
            return None

    class StubTMDB:
        def __init__(self, *args, **kwargs):
            pass

        async def details(self, kind, tmdb_id):
            return {"title": "深层目录影片", "release_date": "2025-01-01"}

    class DummyLease:
        async def assert_owned(self):
            return None

    monkeypatch.setattr(repair, "DirectQuarkAdapter", BoundedStubAdapter)
    monkeypatch.setattr(repair, "TMDBClient", StubTMDB)

    row = SimpleNamespace(id="job_m11", phase="audit", result="{}")
    outcome = await repair._audit_title(session, row, mf, item, get_settings(), DummyLease())
    assert check_calls == ["fid_deep_99"]
    assert outcome["missing_file_ids"] == []
    await session.refresh(src)
    assert src.status == SourceStatus.available


@pytest.mark.asyncio
async def test_m13_incident_notification_backoff_window_and_terminal_clear(session):
    from internal.incidents import (
        NOTIFICATION_RETRY_BACKOFF_MINUTES,
        deliver_notifications,
        record_incident,
        save_notification_config,
    )
    from internal.db.models import Incident

    assert sum(NOTIFICATION_RETRY_BACKOFF_MINUTES) >= 240
    await save_notification_config(
        session,
        enabled=True,
        channel_type="webhook",
        webhook_url="https://notify.example/hook",
        notify_on_system_error=True,
    )
    inc = await record_incident(
        session,
        kind="system_error",
        dedup_key="m13:test",
        title="M13 退避验证",
        message="测试退避阶梯",
        fingerprint="fp1",
    )
    await session.commit()

    def failing_transport(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="service unavailable")

    transport = httpx.MockTransport(failing_transport)
    observed_delays: list[int] = []
    for attempt in range(1, len(NOTIFICATION_RETRY_BACKOFF_MINUTES) + 2):
        before = datetime.now(timezone.utc)
        res = await deliver_notifications(session, transport=transport)
        await session.commit()
        assert res["failed"] == 1
        row = await session.get(Incident, inc.id)
        if attempt <= len(NOTIFICATION_RETRY_BACKOFF_MINUTES):
            assert row.notification_status == "retry"
            assert row.next_notification_at is not None
            next_at = row.next_notification_at
            if next_at.tzinfo is None:
                next_at = next_at.replace(tzinfo=timezone.utc)
            delay_min = round((next_at - before).total_seconds() / 60)
            observed_delays.append(delay_min)
            row.next_notification_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            await session.commit()
        else:
            assert row.notification_status == "failed"
            assert row.next_notification_at is None
    assert observed_delays == list(NOTIFICATION_RETRY_BACKOFF_MINUTES)
