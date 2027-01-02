"""Tests for Quark seed bundle inspection, resumable download, artwork extraction, cold-start hold, and APIs."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import tarfile
from unittest.mock import AsyncMock, patch

from apscheduler.schedulers.asyncio import AsyncIOScheduler
import httpx
import pytest
from sqlalchemy import select

from adapters.quark.base import Source
from adapters.quark.direct import DirectQuarkAdapter
from adapters.quark.qr_login import QuarkQRPollResult
from internal.catalog.seed_bootstrap import (
    COLD_START_HELD_TASK_KEYS,
    SEED_BOOTSTRAP_STATE_KEY,
    ensure_seed_bootstrap_state,
    is_seed_cold_start_hold_active,
    seed_bootstrap_manager,
)
from internal.catalog.seed_bundle import (
    InsufficientQuarkSpaceError,
    SeedBundleError,
    SeedFileEntry,
    classify_seed_source_url,
    detect_image_extension,
    download_http_seed_file,
    download_quark_seed_file,
    extract_artwork_archive,
    inspect_quark_seed_share,
    inspect_seed_source,
    parse_manifest_payload,
    parse_version_folder_name,
)
from internal.common.paths import episode_basename, season_folder
from internal.common.qrcode_svg import encode_qr_matrix, render_qr_terminal
from internal.config.settings import Settings, get_settings
from internal.db.models import (
    ItemStatus,
    MediaEpisode,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
    SystemSetting,
)
from internal.generator.catalog_generator import CatalogGenerator

# Minimal valid JPEG / PNG / WebP byte payloads with real magic headers.
_VALID_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
_VALID_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00"
_VALID_WEBP = b"RIFF\x18\x00\x00\x00WEBPVP8 \x0c\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    base = get_settings().model_dump()
    base.update(
        {
            "quark_adapter_mode": "direct",
            "quark_cookie": "__pus=synthetic_pus; __puus=synthetic_puus",
            "media_library_path": tmp_path / "media-library",
            "logs_path": tmp_path / "logs",
            "seed_bundle_temp_dir": "/StreamWeaveCache/_seed_tmp",
            **overrides,
        }
    )
    return Settings.model_validate(base)


def test_render_qr_terminal_compact_half_block():
    url = "https://su.quark.cn/4_eMHBJ?token=test_token_123456&client_id=532"
    matrix = encode_qr_matrix(url)
    rendered = render_qr_terminal(url, quiet_zone=2)
    lines = rendered.splitlines()
    expected_rows = (len(matrix) + 4 + 1) // 2
    assert len(lines) == expected_rows
    assert all(len(line) == len(matrix) + 4 for line in lines)
    assert set("".join(lines)).issubset({"█", "▀", "▄", " "})
    inverted = render_qr_terminal(url, quiet_zone=2, invert=True)
    assert inverted != rendered


def test_detect_image_extension_and_manifest_validation():
    assert detect_image_extension(_VALID_JPEG) == ".jpg"
    assert detect_image_extension(_VALID_PNG) == ".png"
    assert detect_image_extension(_VALID_WEBP) == ".webp"
    assert detect_image_extension(b"<html>not an image</html>") is None
    assert detect_image_extension(b"short") is None

    sha = hashlib.sha256(b"demo").hexdigest()
    raw = json.dumps(
        {
            "format": "streamweave-seed-bundle",
            "version": 1,
            "generated_at": "2027-01-02T12:00:00Z",
            "label": "2027-01-02 种子包",
            "counts": {"media_item": 120, "artwork_files": 400},
            "files": {
                "metadata": {
                    "filename": "streamweave-catalog.swsnap.gz",
                    "size_bytes": 12345,
                    "sha256": sha,
                },
                "artwork": {
                    "filename": "streamweave-artwork.swart.tar",
                    "size_bytes": 987654,
                    "sha256": sha,
                    "includes_episode_thumbs": True,
                },
            },
        }
    ).encode("utf-8")
    manifest = parse_manifest_payload(raw)
    assert manifest.version == 1
    assert manifest.counts["media_item"] == 120
    assert manifest.metadata_sha256 == sha
    assert manifest.artwork_includes_episode_thumbs is True

    # Reject path traversal filename inside manifest
    bad = json.dumps(
        {
            "format": "streamweave-seed-bundle",
            "version": 1,
            "files": {"metadata": {"filename": "../evil.swsnap.gz", "size_bytes": 10}},
        }
    ).encode("utf-8")
    with pytest.raises(SeedBundleError):
        parse_manifest_payload(bad)


@pytest.mark.asyncio
async def test_direct_quark_member_profile_and_list_share_files(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/account/info":
            return httpx.Response(200, json={"data": {"nickname": "测试夸克号", "member_type": "NORMAL"}})
        if path == "/1/clouddrive/member":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "total_capacity": 6 * 1024**4,
                        "use_capacity": 1 * 1024**4,
                        "member_type": "SUPER_VIP",
                    },
                },
            )
        if path == "/1/clouddrive/share/sharepage/token":
            return httpx.Response(200, json={"code": 0, "data": {"stoken": "stoken_demo"}})
        if path == "/1/clouddrive/share/sharepage/detail":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "list": [
                            {
                                "fid": "f_manifest",
                                "file_name": "manifest.json",
                                "size": 512,
                                "share_fid_token": "tok_m",
                                "dir": False,
                            },
                            {
                                "fid": "f_meta",
                                "file_name": "streamweave-catalog.swsnap.gz",
                                "size": 10_000_000,
                                "share_fid_token": "tok_meta",
                                "dir": False,
                            },
                            {
                                "fid": "f_art",
                                "file_name": "streamweave-artwork.swart.tar",
                                "size": 500_000_000,
                                "share_fid_token": "tok_art",
                                "dir": False,
                            },
                        ]
                    },
                    "metadata": {"_total": 3},
                },
            )
        return httpx.Response(404, json={"code": 404})

    settings = _make_settings(tmp_path)
    adapter = DirectQuarkAdapter(settings, transport=httpx.MockTransport(handler))
    try:
        profile = await adapter.get_member_profile()
        assert profile["nickname"] == "测试夸克号"
        assert profile["member_type"] == "SUPER_VIP"
        assert profile["is_vip"] is True
        assert profile["free_bytes"] == 5 * 1024**4

        assert DirectQuarkAdapter.is_vip_member_type("VIP") is True
        assert DirectQuarkAdapter.is_vip_member_type("Z_VIP") is True
        assert DirectQuarkAdapter.is_vip_member_type("NORMAL") is False
        assert DirectQuarkAdapter.is_vip_member_type("unknown") is None

        pwd_id, stoken, files = await adapter.list_share_files(
            Source(share_url="https://pan.quark.cn/s/seedfolder01")
        )
        assert pwd_id == "seedfolder01"
        assert stoken == "stoken_demo"
        assert [f["file_name"] for f in files] == [
            "manifest.json",
            "streamweave-catalog.swsnap.gz",
            "streamweave-artwork.swart.tar",
        ]
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_download_quark_seed_file_resume_refresh_and_cleanup(tmp_path: Path):
    payload = b"0123456789ABCDEF" * 4096  # 64 KiB
    expected_sha = hashlib.sha256(payload).hexdigest()
    deleted_fids: list[str] = []
    cdn_calls = 0
    free_capacity = 2 * 1024**3  # 2 GiB

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal cdn_calls
        path = request.url.path
        if path == "/1/clouddrive/member":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "total_capacity": 10 * 1024**3,
                        "use_capacity": 10 * 1024**3 - free_capacity,
                        "member_type": "NORMAL",
                    },
                },
            )
        if path == "/1/clouddrive/file/info/path_list":
            return httpx.Response(200, json={"code": 0, "data": [{"fid": "dir_seed_tmp"}]})
        if path == "/1/clouddrive/share/sharepage/save":
            return httpx.Response(200, json={"code": 0, "data": {"task_id": "task_save_1"}})
        if path == "/1/clouddrive/task":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "status": 2,
                        "save_as": {"save_as_top_fids": ["personal_tmp_fid_99"]},
                    },
                },
            )
        if path == "/1/clouddrive/file/download":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        {
                            "fid": "personal_tmp_fid_99",
                            "file_name": "bundle.swsnap.gz",
                            "size": len(payload),
                            "download_url": "https://cdn.example.test/download/bundle",
                        }
                    ],
                },
            )
        if path == "/1/clouddrive/file/delete":
            body = json.loads(request.content.decode("utf-8"))
            deleted_fids.extend(body.get("filelist") or [])
            return httpx.Response(200, json={"code": 0, "data": {}})
        if request.url.host == "cdn.example.test":
            cdn_calls += 1
            rng = request.headers.get("Range")
            if cdn_calls == 1:
                # Deliver only first 16 KiB to force Range resume on next attempt
                return httpx.Response(
                    200,
                    headers={"Content-Length": str(len(payload))},
                    content=payload[:16384],
                )
            if cdn_calls == 2:
                # Simulate expired signed URL -> forces refresh + retry
                return httpx.Response(403)
            assert rng == "bytes=16384-"
            return httpx.Response(
                206,
                headers={"Content-Range": f"bytes 16384-{len(payload) - 1}/{len(payload)}"},
                content=payload[16384:],
            )
        return httpx.Response(404)

    settings = _make_settings(tmp_path)
    adapter = DirectQuarkAdapter(settings, transport=httpx.MockTransport(handler))
    entry = SeedFileEntry(
        kind="metadata",
        filename="bundle.swsnap.gz",
        size_bytes=len(payload),
        sha256=expected_sha,
        fid="share_fid_1",
        parent_id="0",
        share_fid_token="share_tok_1",
    )
    try:
        # 1) Default keep_quark_copy=False: resumes across partial + 403, verifies SHA, deletes temp fid
        dest = tmp_path / "dl" / "bundle.swsnap.gz"
        out_path, retained = await download_quark_seed_file(
            adapter,
            settings,
            pwd_id="seedfolder01",
            stoken="stoken_demo",
            entry=entry,
            dest_path=dest,
            keep_quark_copy=False,
        )
        assert out_path == dest
        assert dest.read_bytes() == payload
        assert retained is None
        assert deleted_fids == ["personal_tmp_fid_99"]
        assert cdn_calls == 3

        # 2) keep_quark_copy=True retains temp fid without calling delete
        deleted_fids.clear()
        cdn_calls = 2  # Start cleanly on 200 full body after setting dest2
        dest2 = tmp_path / "dl" / "bundle_keep.swsnap.gz"
        # Seed partial so attempt hits Range 206 branch directly
        part2 = dest2.with_suffix(dest2.suffix + ".part")
        part2.parent.mkdir(parents=True, exist_ok=True)
        part2.write_bytes(payload[:16384])
        _, retained2 = await download_quark_seed_file(
            adapter,
            settings,
            pwd_id="seedfolder01",
            stoken="stoken_demo",
            entry=entry,
            dest_path=dest2,
            keep_quark_copy=True,
        )
        assert dest2.read_bytes() == payload
        assert retained2 == "personal_tmp_fid_99"
        assert deleted_fids == []

        # 3) Insufficient Quark free space blocks before transfer
        free_capacity = 10 * 1024**2  # only 10 MiB free (< 200 MiB margin)
        with pytest.raises(InsufficientQuarkSpaceError):
            await download_quark_seed_file(
                adapter,
                settings,
                pwd_id="seedfolder01",
                stoken="stoken_demo",
                entry=entry,
                dest_path=tmp_path / "dl" / "bundle_nospace.swsnap.gz",
                keep_quark_copy=False,
            )

        # 4) Bad SHA256 rejects and deletes corrupted partial file
        free_capacity = 2 * 1024**3
        bad_entry = SeedFileEntry(
            kind="metadata",
            filename="bad.swsnap.gz",
            size_bytes=len(payload),
            sha256="0" * 64,
            fid="share_fid_1",
            parent_id="0",
            share_fid_token="share_tok_1",
        )
        dest_bad = tmp_path / "dl" / "bad.swsnap.gz"
        part_bad = dest_bad.with_suffix(dest_bad.suffix + ".part")
        part_bad.write_bytes(payload)
        with pytest.raises(SeedBundleError, match="SHA-256"):
            await download_quark_seed_file(
                adapter,
                settings,
                pwd_id="seedfolder01",
                stoken="stoken_demo",
                entry=bad_entry,
                dest_path=dest_bad,
                existing_temp_fid="personal_tmp_fid_99",
            )
        assert not part_bad.exists()
        assert not dest_bad.exists()
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_extract_artwork_archive_security_and_episode_thumbs(session, tmp_path: Path):
    settings = _make_settings(tmp_path)
    settings.media_library_path.mkdir(parents=True, exist_ok=True)

    movie = MediaItem(
        title="肖申克的救赎",
        year=1994,
        media_type=MediaType.movie,
        tmdb_id="278",
        countries=json.dumps(["美国"]),
        poster_path="/q6y0Go1tsGEsmtFryDOJo3dEmqu.jpg",
        backdrop_path="/kXfqcdQKsToO0OUXHcrrNCHDBzO.jpg",
        status=ItemStatus.active,
        extra_meta=json.dumps({"metadata_hydrated": True}),
    )
    tv = MediaItem(
        title="三体",
        year=2023,
        media_type=MediaType.tv,
        tmdb_id="135238",
        countries=json.dumps(["中国大陆"]),
        poster_path="/tv_poster.jpg",
        backdrop_path="/tv_fanart.jpg",
        status=ItemStatus.active,
        extra_meta=json.dumps({"metadata_hydrated": True}),
    )
    session.add_all([movie, tv])
    await session.flush()
    ep1 = MediaEpisode(
        media_item_id=tv.id,
        season_number=1,
        episode_number=1,
        title="第1集",
        still_path="/ep1.jpg",
    )
    session.add(ep1)
    await session.flush()

    archive_path = tmp_path / "test-artwork.swart.tar"
    with tarfile.open(archive_path, "w") as tf:
        def _add_file(name: str, data: bytes) -> None:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

        # Valid items
        _add_file("v1/movie/278/poster.jpg", _VALID_JPEG)
        _add_file("v1/movie/278/fanart.jpg", _VALID_JPEG)
        _add_file("v1/tv/135238/poster.jpg", _VALID_JPEG)
        _add_file("v1/tv/135238/fanart.jpg", _VALID_JPEG)
        _add_file("v1/tv/135238/season01-poster.jpg", _VALID_PNG)
        _add_file("v1/tv/135238/thumbs/S01E01.jpg", _VALID_JPEG)
        # Unmatched item (should be safely skipped)
        _add_file("v1/movie/999999/poster.jpg", _VALID_JPEG)
        # Malicious entries (must ALL be rejected)
        _add_file("../escape.jpg", _VALID_JPEG)
        _add_file("v1/movie/278/poster.jpg.fake", b"not an image at all")
        _add_file("v1/movie/278/backdrop.jpg", b"<html>fake image payload</html>")
        sym = tarfile.TarInfo(name="v1/movie/278/season01-poster.jpg")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc/passwd"
        tf.addfile(sym)

    summary = await extract_artwork_archive(session, settings, archive_path)
    assert summary.extracted == 6
    assert summary.episode_thumbs_extracted == 1
    assert summary.skipped_unmatched == 1
    assert summary.rejected_unsafe == 4
    assert summary.updated_items == 2

    gen = CatalogGenerator(session, settings)
    movie_dir = gen._artwork_folder(movie)
    tv_dir = gen._artwork_folder(tv)
    assert (movie_dir / "poster.jpg").read_bytes() == _VALID_JPEG
    assert (movie_dir / "fanart.jpg").read_bytes() == _VALID_JPEG
    assert (tv_dir / "poster.jpg").read_bytes() == _VALID_JPEG
    assert (tv_dir / "season01-poster.png").read_bytes() == _VALID_PNG
    expected_thumb = (
        tv_dir
        / season_folder(1)
        / f"{episode_basename(tv.title, 1, 1, tv.year)}-thumb.jpg"
    )
    assert expected_thumb.read_bytes() == _VALID_JPEG
    assert not (tmp_path / "escape.jpg").exists()

    movie_meta = json.loads(movie.extra_meta or "{}")
    tv_meta = json.loads(tv.extra_meta or "{}")
    assert movie_meta["artwork_cached"] is True
    assert tv_meta["artwork_cached"] is True
    assert tv_meta["episode_metadata_cached"] == ["1:1"]
    assert tv_meta["episode_image_size"] == "w780"

    # Re-running extraction is idempotent (skips existing files)
    summary2 = await extract_artwork_archive(session, settings, archive_path)
    assert summary2.extracted == 0
    assert summary2.skipped_existing == 6


@pytest.mark.asyncio
async def test_cold_start_hold_empty_vs_existing_library_and_worker_schedule(session):
    from apps.worker.main import reconcile_task_schedules

    # 1) Fresh empty DB activates cold-start hold
    state = await ensure_seed_bootstrap_state(session)
    assert state["decision"] == "pending"
    assert await is_seed_cold_start_hold_active(session) is True
    await session.commit()

    scheduler = AsyncIOScheduler()
    scheduler.start()
    try:
        fingerprints: dict[str, tuple] = {}
        published_next: dict[str, object] = {}
        await reconcile_task_schedules(scheduler, fingerprints, published_next)
        for held_key in COLD_START_HELD_TASK_KEYS:
            assert scheduler.get_job(held_key) is None

        # 2) Choosing "defer" keeps heavy scrapers held
        await seed_bootstrap_manager.record_decision(session, action="defer", actor="admin")
        await session.commit()
        assert await is_seed_cold_start_hold_active(session) is True
        await reconcile_task_schedules(scheduler, fingerprints, published_next)
        assert scheduler.get_job("tmdb_sync") is None

        # 3) Choosing "skip_self_scrape" releases cold-start hold and schedules tasks
        await seed_bootstrap_manager.record_decision(session, action="skip_self_scrape", actor="admin")
        await session.commit()
        assert await is_seed_cold_start_hold_active(session) is False
        await reconcile_task_schedules(scheduler, fingerprints, published_next)
        assert scheduler.get_job("tmdb_sync") is not None
        assert scheduler.get_job("resource_availability") is not None
    finally:
        scheduler.shutdown(wait=False)

    # 4) Existing non-empty library on upgrade initializes as existing_library (no hold)
    existing_row = await session.get(SystemSetting, SEED_BOOTSTRAP_STATE_KEY)
    if existing_row is not None:
        await session.delete(existing_row)
    session.add(
        MediaItem(
            title="已有老库影片",
            year=2020,
            media_type=MediaType.movie,
            tmdb_id="12345",
            status=ItemStatus.active,
            demo_data=False,
        )
    )
    await session.flush()
    upgraded = await ensure_seed_bootstrap_state(session)
    assert upgraded["decision"] == "existing_library"
    assert await is_seed_cold_start_hold_active(session) is False


@pytest.mark.asyncio
async def test_seed_bootstrap_api_and_qr_poll_membership(client, auth_headers):
    # Initial status on empty DB
    res = await client.get("/api/v1/seed-bootstrap/status", headers=auth_headers)
    assert res.status_code == 200
    body = res.json()
    assert body["decision"] == "pending"
    assert body["cold_start_hold"] is True
    assert body["show_onboarding_panel"] is True

    # Onboarding & global summary endpoints expose seed_bootstrap summary and exact section deep links
    ob = await client.get("/api/v1/dashboard/onboarding", headers=auth_headers)
    assert ob.status_code == 200
    ob_body = ob.json()
    assert ob_body["seed_bootstrap"]["cold_start_hold"] is True
    step_paths = {s["key"]: s["action_path"] for s in ob_body["steps"]}
    assert step_paths["quark"] == "/settings?section=quark"
    assert step_paths["tmdb"] == "/settings?section=tmdb"
    assert step_paths["emby"] == "/settings?section=emby"
    assert step_paths["search_sources"] == "/search-sources"

    gs = await client.get("/api/v1/dashboard/summary", headers=auth_headers)
    assert gs.status_code == 200
    gs_body = gs.json()
    assert gs_body["media_items_count"] == 0
    assert gs_body["seed_bootstrap"]["decision"] == "pending"
    assert gs_body["seed_bootstrap"]["cold_start_hold"] is True
    assert gs_body["seed_bootstrap"]["busy"] is False

    # Save valid & reject invalid source URLs (Quark share & HTTP/HTTPS direct directory)
    for bad_url in (
        "ftp://evil.example.com/seed",
        "file:///etc/passwd",
        "https://pan.quark.cn/not-a-share/123",
        "http://user:pass@seed.example.test:18888/",
        "not-a-url",
    ):
        bad = await client.put(
            "/api/v1/seed-bootstrap/source",
            headers=auth_headers,
            json={"share_url": bad_url, "share_password": ""},
        )
        assert bad.status_code == 400, f"Expected 400 for {bad_url}"

    good_http = await client.put(
        "/api/v1/seed-bootstrap/source",
        headers=auth_headers,
        json={"share_url": "http://seed.example.test:18888/v1.0/manifest.json", "share_password": "ignored"},
    )
    assert good_http.status_code == 200
    assert good_http.json()["share_url"] == "http://seed.example.test:18888/v1.0/"
    assert good_http.json()["source_type"] == "http"
    assert good_http.json()["has_password"] is False

    good = await client.put(
        "/api/v1/seed-bootstrap/source",
        headers=auth_headers,
        json={"share_url": "https://pan.quark.cn/s/abc123def456?entry=foo", "share_password": "abcd"},
    )
    assert good.status_code == 200
    assert good.json()["share_url"] == "https://pan.quark.cn/s/abc123def456"
    assert good.json()["source_type"] == "quark"
    assert good.json()["has_password"] is True

    # Decision transitions via API
    d1 = await client.post(
        "/api/v1/seed-bootstrap/decision",
        headers=auth_headers,
        json={"action": "defer"},
    )
    assert d1.status_code == 200
    assert d1.json()["decision"] == "deferred"
    assert d1.json()["cold_start_hold"] is True

    d2 = await client.post(
        "/api/v1/seed-bootstrap/decision",
        headers=auth_headers,
        json={"action": "skip_self_scrape"},
    )
    assert d2.status_code == 200
    assert d2.json()["decision"] == "skipped_self_scrape"
    assert d2.json()["cold_start_hold"] is False

    # Quark QR poll response includes member fields
    fake_poll = QuarkQRPollResult(
        status="confirmed",
        message="登录成功",
        cookie="__pus=abc; __puus=def",
        nickname="扫码测试号",
    )
    with patch("apps.api.routes.settings.quark_qr_manager.poll_session", new=AsyncMock(return_value=fake_poll)):
        qr_res = await client.get("/api/v1/settings/quark/qr/fake-session-id", headers=auth_headers)
    assert qr_res.status_code == 200
    qr_body = qr_res.json()
    assert qr_body["status"] == "confirmed"
    assert qr_body["configured"] is True
    assert "member_type" in qr_body
    assert "is_vip" in qr_body
    assert "free_bytes" in qr_body

    # Explicit Quark logout revokes web session (best-effort) and clears local credentials
    with patch(
        "adapters.quark.direct.DirectQuarkAdapter.logout_session",
        new=AsyncMock(return_value=True),
    ) as mock_logout:
        lo_res = await client.post("/api/v1/settings/quark/logout", headers=auth_headers)
    assert lo_res.status_code == 200
    lo_body = lo_res.json()
    assert lo_body["ok"] is True
    assert lo_body["configured"] is False
    assert mock_logout.await_count <= 1  # invoked when adapter_mode == direct

    st_after = await client.get("/api/v1/settings", headers=auth_headers)
    assert st_after.status_code == 200
    assert st_after.json()["groups"]["quark"]["quark_cookie"]["configured"] is False


@pytest.mark.asyncio
async def test_local_build_seed_bundle_roundtrip_if_present(session, tmp_path: Path):
    local_script = Path(__file__).resolve().parents[1] / "scripts" / "local" / "build_seed_bundle.py"
    if not local_script.is_file():
        pytest.skip("Local maintainer script is gitignored and not present in this checkout")

    import importlib.util

    spec = importlib.util.spec_from_file_location("local_build_seed_bundle", local_script)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    settings = get_settings()
    movie = MediaItem(
        title="盗梦空间",
        year=2010,
        media_type=MediaType.movie,
        tmdb_id="27205",
        countries=json.dumps(["美国"]),
        poster_path="/inception_poster.jpg",
        backdrop_path="/inception_fanart.jpg",
        status=ItemStatus.active,
        extra_meta=json.dumps({"metadata_hydrated": True, "publishable": True}),
    )
    session.add(movie)
    await session.flush()
    mf = MediaFile(
        media_item_id=movie.id,
        filename="Inception.2010.2160p.mkv",
        status=ItemStatus.active,
    )
    session.add(mf)
    await session.flush()
    session.add(
        MediaSource(
            media_file_id=mf.id,
            provider="quark",
            share_url="https://pan.quark.cn/s/abcdef123456",
            share_id="abcdef123456",
            share_file_id="fid_1",
            status=SourceStatus.available,
        )
    )
    await session.commit()

    gen = CatalogGenerator(session, settings)
    folder = gen._artwork_folder(movie)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "poster.jpg").write_bytes(_VALID_JPEG)
    (folder / "fanart.jpg").write_bytes(_VALID_JPEG)

    out_dir = tmp_path / "release"
    import argparse

    ns = argparse.Namespace(
        output_dir=out_dir,
        scope="full",
        label="测试构建包",
        no_search_index=False,
        no_credits=False,
        no_artwork=False,
        no_episode_thumbs=False,
    )
    code = await mod._run(ns)
    assert code == 0

    manifest_file = out_dir / "manifest.json"
    cat_file = out_dir / "streamweave-catalog.swsnap.gz"
    art_file = out_dir / "streamweave-artwork.swart.tar"
    assert manifest_file.is_file()
    assert cat_file.is_file()
    assert art_file.is_file()

    manifest = parse_manifest_payload(manifest_file.read_bytes())
    assert manifest.counts["media_item"] == 1
    assert manifest.counts["artwork_files"] == 2
    assert manifest.metadata_sha256 == hashlib.sha256(cat_file.read_bytes()).hexdigest()
    assert manifest.artwork_sha256 == hashlib.sha256(art_file.read_bytes()).hexdigest()


@pytest.mark.asyncio
async def test_seed_bootstrap_full_pipeline_end_to_end(session, tmp_path: Path):
    """End-to-end pipeline: inspect -> download manifest/meta/artwork -> import -> extract -> publish -> cleanup."""
    import gzip

    # Build a valid sanitized .swsnap.gz containing 1 movie + 1 file + 1 public Quark source
    snap_lines = [
        {
            "record_type": "manifest",
            "data": {
                "format": "streamweave-catalog-snapshot",
                "version": 1,
                "scope": "full",
                "sanitized": True,
                "artwork_included": False,
            },
        },
        {
            "record_type": "media_item",
            "data": {
                "id": "seed-item-278",
                "media_type": "movie",
                "title": "肖申克的救赎",
                "original_title": "The Shawshank Redemption",
                "year": 1994,
                "overview": "经典剧情片",
                "countries": json.dumps(["美国"]),
                "poster_path": "/poster278.jpg",
                "backdrop_path": "/fanart278.jpg",
                "tmdb_id": "278",
                "extra_meta": json.dumps({"metadata_hydrated": True, "publishable": True}),
            },
        },
        {
            "record_type": "media_file",
            "data": {
                "id": "seed-file-278",
                "media_item_id": "seed-item-278",
                "episode_id": None,
                "filename": "Shawshank.1994.2160p.mkv",
                "file_size": 10 * 1024**3,
                "resolution": "2160p",
                "codec": "H.265",
                "hdr_type": "HDR10",
            },
        },
        {
            "record_type": "media_source",
            "data": {
                "id": "seed-src-278",
                "media_file_id": "seed-file-278",
                "provider": "quark",
                "share_url": "https://pan.quark.cn/s/shawshank99",
                "share_id": "shawshank99",
                "share_file_id": "sfid_278",
                "share_parent_id": "0",
                "share_password": None,
                "priority": 1,
            },
        },
        {"record_type": "summary", "data": {"counts": {"media_item": 1}}},
    ]
    buf_snap = io.BytesIO()
    with gzip.GzipFile(fileobj=buf_snap, mode="wb") as gz:
        for obj in snap_lines:
            gz.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    snap_bytes = buf_snap.getvalue()

    buf_art = io.BytesIO()
    with tarfile.open(fileobj=buf_art, mode="w") as tf:
        for name, data in (
            ("v1/movie/278/poster.jpg", _VALID_JPEG),
            ("v1/movie/278/fanart.jpg", _VALID_JPEG),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    art_bytes = buf_art.getvalue()

    manifest_bytes = json.dumps(
        {
            "format": "streamweave-seed-bundle",
            "version": 1,
            "generated_at": "2027-01-02T12:00:00Z",
            "label": "E2E 种子测试包",
            "counts": {"media_item": 1, "media_source": 1, "artwork_files": 2},
            "files": {
                "metadata": {
                    "filename": "streamweave-catalog.swsnap.gz",
                    "size_bytes": len(snap_bytes),
                    "sha256": hashlib.sha256(snap_bytes).hexdigest(),
                },
                "artwork": {
                    "filename": "streamweave-artwork.swart.tar",
                    "size_bytes": len(art_bytes),
                    "sha256": hashlib.sha256(art_bytes).hexdigest(),
                    "includes_episode_thumbs": True,
                },
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")

    payloads = {
        "fid_m": manifest_bytes,
        "fid_meta": snap_bytes,
        "fid_art": art_bytes,
    }
    task_to_fid: dict[str, str] = {}
    deleted_fids: list[str] = []
    save_counter = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal save_counter
        p = request.url.path
        if p == "/1/clouddrive/member":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "total_capacity": 6 * 1024**4,
                        "use_capacity": 100 * 1024**3,
                        "member_type": "SUPER_VIP",
                    },
                },
            )
        if p == "/1/clouddrive/share/sharepage/token":
            return httpx.Response(200, json={"code": 0, "data": {"stoken": "st_e2e"}})
        if p == "/1/clouddrive/share/sharepage/detail":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "list": [
                            {"fid": "fid_m", "file_name": "manifest.json", "size": len(manifest_bytes), "share_fid_token": "tm", "dir": False},
                            {"fid": "fid_meta", "file_name": "streamweave-catalog.swsnap.gz", "size": len(snap_bytes), "share_fid_token": "tmeta", "dir": False},
                            {"fid": "fid_art", "file_name": "streamweave-artwork.swart.tar", "size": len(art_bytes), "share_fid_token": "tart", "dir": False},
                        ]
                    },
                    "metadata": {"_total": 3},
                },
            )
        if p == "/1/clouddrive/file/info/path_list":
            return httpx.Response(200, json={"code": 0, "data": [{"fid": "dir_tmp"}]})
        if p == "/1/clouddrive/share/sharepage/save":
            save_counter += 1
            body = json.loads(request.content.decode("utf-8"))
            src_fid = body["fid_list"][0]
            tid = f"t_{save_counter}"
            task_to_fid[tid] = f"tmp_{src_fid}"
            return httpx.Response(200, json={"code": 0, "data": {"task_id": tid}})
        if p == "/1/clouddrive/task":
            tid = request.url.params.get("task_id") or ""
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {"status": 2, "save_as": {"save_as_top_fids": [task_to_fid[tid]]}},
                },
            )
        if p == "/1/clouddrive/file/download":
            body = json.loads(request.content.decode("utf-8"))
            fid = body["fids"][0]
            src_fid = fid.removeprefix("tmp_")
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        {
                            "fid": fid,
                            "file_name": src_fid,
                            "size": len(payloads[src_fid]),
                            "download_url": f"https://cdn.e2e.test/{src_fid}",
                        }
                    ],
                },
            )
        if p == "/1/clouddrive/file/delete":
            body = json.loads(request.content.decode("utf-8"))
            deleted_fids.extend(body.get("filelist") or [])
            return httpx.Response(200, json={"code": 0, "data": {}})
        if request.url.host == "cdn.e2e.test":
            src_fid = p.lstrip("/")
            return httpx.Response(200, content=payloads[src_fid])
        return httpx.Response(404)

    settings = _make_settings(tmp_path)
    adapter = DirectQuarkAdapter(settings, transport=httpx.MockTransport(handler))
    try:
        summary = await seed_bootstrap_manager.run_import_pipeline(
            mode="full",
            keep_quark_copy=False,
            share_url="https://pan.quark.cn/s/seedfolder01",
            publish=True,
            actor="test",
            adapter_override=adapter,
        )
    finally:
        await adapter.aclose()

    assert summary["metadata_imported"]["media_item"] == 1
    assert summary["artwork_extracted"]["extracted"] == 2
    assert summary["published"]["strm_files"] == 1
    assert summary["published"]["nfo_files"] >= 1
    assert summary["retained_quark_fids"] == []
    # All 3 temporary Quark files (manifest, catalog, artwork) were precisely deleted
    assert set(deleted_fids) == {"tmp_fid_m", "tmp_fid_meta", "tmp_fid_art"}

    # Cold-start hold is now lifted and state is completed
    session.expire_all()
    assert await is_seed_cold_start_hold_active(session) is False
    final_state = await ensure_seed_bootstrap_state(session)
    assert final_state["decision"] == "completed"
    assert final_state["metadata_imported"] is True
    assert final_state["artwork_imported"] is True
    imported_item = (
        await session.scalars(select(MediaItem).where(MediaItem.tmdb_id == "278"))
    ).first()
    assert imported_item is not None
    assert json.loads(imported_item.extra_meta or "{}").get("artwork_cached") is True


def test_version_folder_parsing_and_source_url_classification():
    assert parse_version_folder_name("v1.0") == (1, 0, 0, 0)
    assert parse_version_folder_name("1.0") == (1, 0, 0, 0)
    assert parse_version_folder_name("1.1") == (1, 1, 0, 0)
    assert parse_version_folder_name("v1.10") == (1, 10, 0, 0)
    assert parse_version_folder_name("v1.10") > parse_version_folder_name("v1.2")  # type: ignore[operator]
    assert parse_version_folder_name("v2.3.4") == (2, 3, 4, 0)
    assert parse_version_folder_name("StreamWeave种子数据包") is None
    assert parse_version_folder_name("v1.0-beta") is None
    assert parse_version_folder_name("../v1.0") is None

    st_q, url_q = classify_seed_source_url("https://pan.quark.cn/s/example12345?entry=test")
    assert st_q == "quark"
    assert url_q == "https://pan.quark.cn/s/example12345"

    st_h, url_h = classify_seed_source_url("http://seed.example.test:18888")
    assert st_h == "http"
    assert url_h == "http://seed.example.test:18888/"

    st_h2, url_h2 = classify_seed_source_url("http://seed.example.test:18888/v1.0/manifest.json")
    assert st_h2 == "http"
    assert url_h2 == "http://seed.example.test:18888/v1.0/"

    for bad in (
        "ftp://seed.example.test/seed",
        "file:///Users/test/seed",
        "http://admin:secret@seed.example.test:18888/",
        "http://seed.example.test:18888/?token=abc",
        "http://seed.example.test:18888/../etc/",
        "https://pan.quark.cn/bad/path",
    ):
        with pytest.raises(SeedBundleError):
            classify_seed_source_url(bad)


@pytest.mark.asyncio
async def test_inspect_quark_seed_share_version_subfolders_and_artwork_fallback(tmp_path: Path):
    """Quark share with v1.0 (full) and 1.1 (metadata-only) auto-picks 1.1 and reuses v1.0 artwork."""
    sha_meta_v10 = hashlib.sha256(b"meta-v1.0").hexdigest()
    sha_art_v10 = hashlib.sha256(b"art-v1.0").hexdigest()
    sha_meta_v11 = hashlib.sha256(b"meta-v1.1").hexdigest()

    manifest_v10 = json.dumps(
        {
            "format": "streamweave-seed-bundle",
            "version": 1,
            "generated_at": "2027-01-01T00:00:00Z",
            "label": "v1.0 初始全量包",
            "counts": {"media_item": 100, "artwork_files": 500},
            "files": {
                "metadata": {"filename": "streamweave-catalog.swsnap.gz", "size_bytes": 1000, "sha256": sha_meta_v10},
                "artwork": {"filename": "streamweave-artwork.swart.tar", "size_bytes": 9000, "sha256": sha_art_v10},
            },
        }
    ).encode("utf-8")
    manifest_v11 = json.dumps(
        {
            "format": "streamweave-seed-bundle",
            "version": 1,
            "generated_at": "2027-02-01T00:00:00Z",
            "label": "1.1 增量元数据包",
            "counts": {"media_item": 120},
            "files": {
                "metadata": {"filename": "streamweave-catalog.swsnap.gz", "size_bytes": 1200, "sha256": sha_meta_v11},
            },
        }
    ).encode("utf-8")

    task_to_fid: dict[str, str] = {}
    save_counter = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal save_counter
        p = request.url.path
        if p == "/1/clouddrive/share/sharepage/token":
            return httpx.Response(200, json={"code": 0, "data": {"stoken": "st_ver"}})
        if p == "/1/clouddrive/share/sharepage/detail":
            pdir = request.url.params.get("pdir_fid") or "0"
            if pdir == "0":
                rows = [
                    {"fid": "dir_root", "file_name": "StreamWeave种子数据包", "dir": True},
                ]
            elif pdir == "dir_root":
                rows = [
                    {"fid": "dir_v10", "file_name": "v1.0", "dir": True},
                    {"fid": "dir_11", "file_name": "1.1", "dir": True},
                    {"fid": "dir_notes", "file_name": "说明文档", "dir": True},
                ]
            elif pdir == "dir_v10":
                rows = [
                    {"fid": "f_m10", "file_name": "manifest.json", "size": len(manifest_v10), "share_fid_token": "tm10", "dir": False, "updated_at": 1000},
                    {"fid": "f_meta10", "file_name": "streamweave-catalog.swsnap.gz", "size": 1000, "share_fid_token": "tmeta10", "dir": False, "updated_at": 1000},
                    {"fid": "f_art10", "file_name": "streamweave-artwork.swart.tar", "size": 9000, "share_fid_token": "tart10", "dir": False, "updated_at": 1000},
                ]
            elif pdir == "dir_11":
                rows = [
                    {"fid": "f_m11", "file_name": "manifest.json", "size": len(manifest_v11), "share_fid_token": "tm11", "dir": False, "updated_at": 2000},
                    {"fid": "f_meta11", "file_name": "streamweave-catalog.swsnap.gz", "size": 1200, "share_fid_token": "tmeta11", "dir": False, "updated_at": 2000},
                ]
            else:
                rows = []
            return httpx.Response(200, json={"code": 0, "data": {"list": rows}, "metadata": {"_total": len(rows)}})
        if p == "/1/clouddrive/file/info/path_list":
            return httpx.Response(200, json={"code": 0, "data": [{"fid": "dir_tmp"}]})
        if p == "/1/clouddrive/share/sharepage/save":
            save_counter += 1
            src_fid = json.loads(request.content.decode("utf-8"))["fid_list"][0]
            tid = f"t_{save_counter}"
            task_to_fid[tid] = f"tmp_{src_fid}"
            return httpx.Response(200, json={"code": 0, "data": {"task_id": tid}})
        if p == "/1/clouddrive/task":
            tid = request.url.params.get("task_id") or ""
            return httpx.Response(200, json={"code": 0, "data": {"status": 2, "save_as": {"save_as_top_fids": [task_to_fid[tid]]}}})
        if p == "/1/clouddrive/file/download":
            fid = json.loads(request.content.decode("utf-8"))["fids"][0]
            payload = manifest_v11 if fid == "tmp_f_m11" else manifest_v10
            return httpx.Response(
                200,
                json={"code": 0, "data": [{"fid": fid, "file_name": "manifest.json", "size": len(payload), "download_url": f"https://cdn.ver.test/{fid}"}]},
            )
        if p == "/1/clouddrive/file/delete":
            return httpx.Response(200, json={"code": 0, "data": {}})
        if request.url.host == "cdn.ver.test":
            return httpx.Response(200, content=manifest_v11 if "tmp_f_m11" in p else manifest_v10)
        return httpx.Response(404)

    settings = _make_settings(tmp_path)
    adapter = DirectQuarkAdapter(settings, transport=httpx.MockTransport(handler))
    try:
        insp = await inspect_quark_seed_share(
            settings,
            share_url="https://pan.quark.cn/s/versioned01",
            adapter=adapter,
        )
    finally:
        await adapter.aclose()

    assert insp.source_type == "quark"
    assert insp.selected_version == "1.1"
    assert insp.available_versions == ["1.1", "v1.0"]
    assert insp.metadata_entry is not None
    assert insp.metadata_entry.fid == "f_meta11"
    assert insp.metadata_entry.sha256 == sha_meta_v11
    assert insp.artwork_entry is not None
    assert insp.artwork_entry.fid == "f_art10"
    assert insp.artwork_entry.sha256 == sha_art_v10
    assert insp.artwork_version == "v1.0"
    assert any("复用 v1.0" in w for w in insp.warnings)


@pytest.mark.asyncio
async def test_http_seed_source_versioned_resume_and_e2e_pipeline(session, tmp_path: Path):
    """HTTP direct seed directory with v1.0/ and 1.2/ works without Quark login and supports Range resume."""
    import gzip

    snap_lines = [
        {
            "record_type": "manifest",
            "data": {"format": "streamweave-catalog-snapshot", "version": 1, "scope": "full", "sanitized": True, "artwork_included": False},
        },
        {
            "record_type": "media_item",
            "data": {
                "id": "http-item-550",
                "media_type": "movie",
                "title": "搏击俱乐部",
                "original_title": "Fight Club",
                "year": 1999,
                "overview": "直链测试影片",
                "countries": json.dumps(["美国"]),
                "poster_path": "/poster550.jpg",
                "backdrop_path": "/fanart550.jpg",
                "tmdb_id": "550",
                "extra_meta": json.dumps({"metadata_hydrated": True, "publishable": True}),
            },
        },
        {
            "record_type": "media_file",
            "data": {
                "id": "http-file-550",
                "media_item_id": "http-item-550",
                "episode_id": None,
                "filename": "Fight.Club.1999.2160p.mkv",
                "file_size": 8 * 1024**3,
                "resolution": "2160p",
            },
        },
        {
            "record_type": "media_source",
            "data": {
                "id": "http-src-550",
                "media_file_id": "http-file-550",
                "provider": "quark",
                "share_url": "https://pan.quark.cn/s/fightclub99",
                "share_id": "fightclub99",
                "share_file_id": "sfid_550",
                "share_parent_id": "0",
                "priority": 1,
            },
        },
        {"record_type": "summary", "data": {"counts": {"media_item": 1}}},
    ]
    buf_snap = io.BytesIO()
    with gzip.GzipFile(fileobj=buf_snap, mode="wb") as gz:
        for obj in snap_lines:
            gz.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    snap_bytes = buf_snap.getvalue()

    buf_art = io.BytesIO()
    with tarfile.open(fileobj=buf_art, mode="w") as tf:
        for name, data in (
            ("v1/movie/550/poster.jpg", _VALID_JPEG),
            ("v1/movie/550/fanart.jpg", _VALID_JPEG),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    art_bytes = buf_art.getvalue()

    manifest_v10 = json.dumps(
        {
            "format": "streamweave-seed-bundle",
            "version": 1,
            "generated_at": "2027-01-01T00:00:00Z",
            "label": "v1.0 全量种子包",
            "counts": {"media_item": 1, "artwork_files": 2},
            "files": {
                "metadata": {"filename": "streamweave-catalog.swsnap.gz", "size_bytes": len(snap_bytes), "sha256": hashlib.sha256(snap_bytes).hexdigest()},
                "artwork": {"filename": "streamweave-artwork.swart.tar", "size_bytes": len(art_bytes), "sha256": hashlib.sha256(art_bytes).hexdigest()},
            },
        }
    ).encode("utf-8")

    manifest_12 = json.dumps(
        {
            "format": "streamweave-seed-bundle",
            "version": 1,
            "generated_at": "2027-02-01T00:00:00Z",
            "label": "1.2 最新元数据包",
            "counts": {"media_item": 1, "artwork_files": 2},
            "files": {
                "metadata": {"filename": "streamweave-catalog.swsnap.gz", "size_bytes": len(snap_bytes), "sha256": hashlib.sha256(snap_bytes).hexdigest()},
            },
        }
    ).encode("utf-8")

    meta_get_calls = 0

    def http_handler(request: httpx.Request) -> httpx.Response:
        nonlocal meta_get_calls
        p = request.url.path
        if p == "/":
            return httpx.Response(
                200,
                text='<html><body><a href="v1.0/">v1.0/</a><a href="1.2/">1.2/</a><a href="README.txt">README.txt</a></body></html>',
            )
        if p == "/v1.0/manifest.json":
            return httpx.Response(200, content=manifest_v10)
        if p == "/1.2/manifest.json":
            return httpx.Response(200, content=manifest_12)
        if p in {"/v1.0/streamweave-catalog.swsnap.gz", "/1.2/streamweave-catalog.swsnap.gz"}:
            if request.method == "HEAD":
                return httpx.Response(200, headers={"Content-Length": str(len(snap_bytes))})
            meta_get_calls += 1
            rng = request.headers.get("Range")
            split_at = len(snap_bytes) // 2
            if meta_get_calls == 1:
                return httpx.Response(
                    200,
                    headers={"Content-Length": str(len(snap_bytes))},
                    content=snap_bytes[:split_at],
                )
            assert rng == f"bytes={split_at}-"
            return httpx.Response(
                206,
                headers={"Content-Range": f"bytes {split_at}-{len(snap_bytes) - 1}/{len(snap_bytes)}"},
                content=snap_bytes[split_at:],
            )
        if p == "/v1.0/streamweave-artwork.swart.tar":
            if request.method == "HEAD":
                return httpx.Response(200, headers={"Content-Length": str(len(art_bytes))})
            return httpx.Response(200, headers={"Content-Length": str(len(art_bytes))}, content=art_bytes)
        return httpx.Response(404)

    transport = httpx.MockTransport(http_handler)
    # No Quark cookie at all — HTTP direct source must work cleanly without Quark login!
    settings = _make_settings(tmp_path, quark_cookie="", quark_adapter_mode="mock")
    insp = await inspect_seed_source(
        settings,
        share_url="http://seed.example.test:18888",
        http_transport=transport,
    )
    assert insp.source_type == "http"
    assert insp.selected_version == "1.2"
    assert insp.available_versions == ["1.2", "v1.0"]
    assert insp.artwork_version == "v1.0"
    assert insp.metadata_entry is not None
    assert insp.metadata_entry.download_url == "http://seed.example.test:18888/1.2/streamweave-catalog.swsnap.gz"
    assert insp.artwork_entry is not None
    assert insp.artwork_entry.download_url == "http://seed.example.test:18888/v1.0/streamweave-artwork.swart.tar"
    pub = insp.to_public_dict()
    assert pub["required_temp_quark_bytes"] == 0
    assert pub["selected_version"] == "1.2"
    assert pub["source_type"] == "http"

    # Full pipeline import via HTTP direct source with Range resume & detailed progress reporting
    observed_stages: dict[str, dict] = {}

    def _capture_progress(phase: str, prog: dict) -> None:
        observed_stages[prog.get("stage") or ""] = {"phase": phase, **prog}

    summary = await seed_bootstrap_manager.run_import_pipeline(
        mode="full",
        share_url="http://seed.example.test:18888/",
        publish=True,
        actor="test-http",
        on_update=_capture_progress,
        http_transport_override=transport,
    )
    assert meta_get_calls == 2
    assert summary["source_type"] == "http"
    assert summary["selected_version"] == "1.2"
    assert summary["artwork_version"] == "v1.0"
    assert summary["metadata_imported"]["media_item"] == 1
    assert summary["artwork_extracted"]["extracted"] == 2
    assert summary["published"]["strm_files"] == 1
    assert summary["retained_quark_fids"] == []

    # Verify detailed progress payloads across auditing, importing, extracting, and publishing
    assert "importing_metadata" in observed_stages
    imp_prog = observed_stages["importing_metadata"]
    assert imp_prog["percent"] == 100
    assert "tables" in imp_prog["details"]
    assert imp_prog["details"]["tables"]["media_item"]["inserted"] == 1
    assert any(s["key"] == "metadata_import" for s in imp_prog["steps"])

    assert "extracting_artwork" in observed_stages
    ext_prog = observed_stages["extracting_artwork"]
    assert ext_prog["percent"] == 100
    assert "搏击俱乐部" in ext_prog["current_target"]

    assert "publishing" in observed_stages
    pub_prog = observed_stages["publishing"]
    assert pub_prog["details"]["strm_files"] == 1
    assert "搏击俱乐部" in pub_prog["current_target"] or pub_prog["details"]["movies"] == 1

    session.expire_all()
    assert await is_seed_cold_start_hold_active(session) is False
    item = (await session.scalars(select(MediaItem).where(MediaItem.tmdb_id == "550"))).first()
    assert item is not None
    assert json.loads(item.extra_meta or "{}").get("artwork_cached") is True


@pytest.mark.asyncio
async def test_dashboard_summary_reads_live_progress_when_seed_bootstrap_busy(client, auth_headers):
    """Regression test: /dashboard/summary must not fail when seed_bootstrap_manager is busy."""
    seed_bootstrap_manager._live_phase = "正在导入影视作品（100/200）"
    seed_bootstrap_manager._live_progress = {
        "stage": "importing_metadata",
        "percent": 50,
        "current_step": "导入目录与搜索索引",
        "current_target": "影视作品 · 盗梦空间 (2010)",
    }
    try:
        live = await seed_bootstrap_manager.read_live_progress()
        assert live is not None
        assert live["phase"] == "正在导入影视作品（100/200）"
        assert live["progress"]["percent"] == 50

        with patch.object(seed_bootstrap_manager, "is_busy", new=AsyncMock(return_value=True)):
            resp = await client.get("/api/v1/dashboard/summary", headers=auth_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["seed_bootstrap"]["busy"] is True
        assert body["seed_bootstrap"]["phase"] == "正在导入影视作品（100/200）"
    finally:
        seed_bootstrap_manager._live_phase = ""
        seed_bootstrap_manager._live_progress = None


def test_seed_local_disk_space_precheck_and_inspect_fields(tmp_path: Path):
    from internal.catalog.seed_bundle import (
        InsufficientLocalSpaceError,
        SeedFileEntry,
        SeedInspection,
        check_local_disk_space_for_entry,
    )

    meta_entry = SeedFileEntry(
        kind="metadata",
        filename="streamweave-catalog.swsnap.gz",
        fid="m1",
        size_bytes=120 * 1024 * 1024,
        share_fid_token="",
    )
    art_entry = SeedFileEntry(
        kind="artwork",
        filename="streamweave-artwork.swart.tar",
        fid="a1",
        size_bytes=20 * 1024**3,
        share_fid_token="",
    )
    insp = SeedInspection(
        share_url="http://seed.example.test:18888/",
        pwd_id="http",
        stoken="",
        manifest=None,
        manifest_entry=None,
        metadata_entry=meta_entry,
        artwork_entry=art_entry,
        source_type="http",
    )

    # Same filesystem with only 25 GiB free: enough for metadata, NOT enough for 20 GiB download + 20 GiB extract
    pub_tight = insp.to_public_dict(
        local_download_free_bytes=25 * 1024**3,
        local_media_free_bytes=25 * 1024**3,
        local_same_fs=True,
    )
    assert pub_tight["local_enough_space_for_metadata"] is True
    assert pub_tight["local_enough_space_for_artwork"] is False
    assert pub_tight["local_enough_space_for_full"] is False
    assert pub_tight["local_required_bytes_for_full"] > 40 * 1024**3

    # Same filesystem with 50 GiB free: enough for full
    pub_ok = insp.to_public_dict(
        local_download_free_bytes=50 * 1024**3,
        local_media_free_bytes=50 * 1024**3,
        local_same_fs=True,
    )
    assert pub_ok["local_enough_space_for_full"] is True

    # Pre-check raises InsufficientLocalSpaceError immediately when local free space is tight
    with patch("internal.catalog.seed_bundle.get_local_free_bytes", return_value=2 * 1024**3):
        with pytest.raises(InsufficientLocalSpaceError, match="本机磁盘剩余空间不足"):
            check_local_disk_space_for_entry(
                entry=art_entry,
                dest_path=tmp_path / "dl" / art_entry.filename,
                media_root=tmp_path / "media",
                include_extract=True,
            )


@pytest.mark.asyncio
async def test_seed_bootstrap_full_publishes_metadata_when_artwork_lacks_space(session, tmp_path: Path):
    """Regression: if artwork fails due to insufficient local disk space, STRM/NFO must STILL be published."""
    import gzip
    from internal.catalog.seed_bundle import InsufficientLocalSpaceError

    snap_lines = [
        {
            "record_type": "manifest",
            "data": {
                "format": "streamweave-catalog-snapshot",
                "version": 1,
                "scope": "full",
                "sanitized": True,
                "artwork_included": False,
            },
        },
        {
            "record_type": "media_item",
            "data": {
                "id": "seed-item-space-1",
                "media_type": "movie",
                "title": "星际穿越",
                "original_title": "Interstellar",
                "year": 2014,
                "overview": "科幻经典",
                "countries": json.dumps(["美国"]),
                "poster_path": "https://image.tmdb.org/t/p/original/interstellar_poster.jpg",
                "backdrop_path": "https://image.tmdb.org/t/p/original/interstellar_fanart.jpg",
                "tmdb_id": "157336",
                "extra_meta": json.dumps({"metadata_hydrated": True, "publishable": True}),
            },
        },
        {
            "record_type": "media_file",
            "data": {
                "id": "seed-file-space-1",
                "media_item_id": "seed-item-space-1",
                "episode_id": None,
                "filename": "Interstellar.2014.2160p.mkv",
                "file_size": 12 * 1024**3,
                "resolution": "2160p",
            },
        },
        {
            "record_type": "media_source",
            "data": {
                "id": "seed-src-space-1",
                "media_file_id": "seed-file-space-1",
                "provider": "quark",
                "share_url": "https://pan.quark.cn/s/interstellar1",
                "share_id": "interstellar1",
                "share_file_id": "sfid_157336",
                "share_parent_id": "0",
                "priority": 1,
            },
        },
        {"record_type": "summary", "data": {"counts": {"media_item": 1}}},
    ]
    buf_snap = io.BytesIO()
    with gzip.GzipFile(fileobj=buf_snap, mode="wb") as gz:
        for obj in snap_lines:
            gz.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    snap_bytes = buf_snap.getvalue()

    manifest_bytes = json.dumps(
        {
            "format": "streamweave-seed-bundle",
            "version": 1,
            "generated_at": "2027-01-02T12:00:00Z",
            "label": "满盘兜底测试包",
            "counts": {"media_item": 1, "artwork_files": 99999},
            "files": {
                "metadata": {
                    "filename": "streamweave-catalog.swsnap.gz",
                    "size_bytes": len(snap_bytes),
                    "sha256": hashlib.sha256(snap_bytes).hexdigest(),
                },
                "artwork": {
                    "filename": "streamweave-artwork.swart.tar",
                    "size_bytes": 25 * 1024**3,
                    "sha256": "0" * 64,
                },
            },
        }
    ).encode("utf-8")

    def http_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(200, text='<a href="v1.0/">v1.0/</a>')
        if request.url.path == "/v1.0/manifest.json":
            return httpx.Response(200, content=manifest_bytes)
        if request.url.path == "/v1.0/streamweave-catalog.swsnap.gz":
            return httpx.Response(200, headers={"Content-Length": str(len(snap_bytes))}, content=snap_bytes)
        if request.url.path == "/v1.0/streamweave-artwork.swart.tar":
            if request.method == "HEAD":
                return httpx.Response(200, headers={"Content-Length": str(25 * 1024**3)})
            return httpx.Response(500)
        return httpx.Response(404)

    transport = httpx.MockTransport(http_handler)

    def _fake_space_check(*, entry, dest_path, media_root=None, include_extract=False):
        if entry.kind == "artwork":
            raise InsufficientLocalSpaceError(
                50 * 1024**3,
                10 * 1024**3,
                entry.filename,
                stage_label="下载并解压",
            )

    with patch("internal.catalog.seed_bootstrap.check_local_disk_space_for_entry", side_effect=_fake_space_check):
        summary = await seed_bootstrap_manager.run_import_pipeline(
            mode="full",
            share_url="http://seed.example.test:18888/",
            publish=True,
            actor="test-space-fallback",
            http_transport_override=transport,
        )

    assert summary["metadata_imported"]["media_item"] == 1
    assert summary["published"] is not None
    assert summary["published"]["strm_files"] == 1
    assert summary.get("artwork_error") and "本机磁盘剩余空间不足" in summary["artwork_error"]

    session.expire_all()
    state = await ensure_seed_bootstrap_state(session)
    assert state["metadata_imported"] is True
    assert state["artwork_imported"] is False
    assert state["decision"] == "partial_metadata_only"



