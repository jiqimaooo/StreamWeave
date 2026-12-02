"""Tests for sanitized catalog snapshot export, security audit, and round-trip import."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest
from sqlalchemy import delete, select

from internal.catalog.snapshot import (
    audit_snapshot_archive,
    collect_environment_secrets,
    export_catalog_snapshot,
    import_catalog_snapshot,
)
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    CopyStatus,
    ItemStatus,
    MediaCredit,
    MediaEpisode,
    MediaFile,
    MediaItem,
    MediaPerson,
    MediaSource,
    MediaType,
    PersonalCopy,
    PlaybackLog,
    PlaybackStatus,
    SearchIndexEntry,
    SourceStatus,
    SystemSetting,
)
from internal.security.auth import encrypt_secret


@pytest.mark.asyncio
async def test_snapshot_export_strips_all_secrets_and_roundtrips(session, tmp_path: Path):
    # Populate both public catalog rows and sensitive private rows
    session.add(
        SystemSetting(
            key="quark_cookie",
            value=encrypt_secret("__pus=synthetic_pus_999999; __puus=synthetic_puus_888888"),
            is_secret=True,
        )
    )
    movie = MediaItem(
        title="星际穿越",
        original_title="Interstellar",
        year=2014,
        media_type=MediaType.movie,
        tmdb_id="157336",
        poster_path="/gEU2QniE6E77NI6lCU6MxlNBvIx.jpg",
        backdrop_path="/home/exampleuser/leak_local.jpg",  # Must be stripped!
        status=ItemStatus.active,
        extra_meta=json.dumps(
            {
                "content_kind": "movie",
                "artwork_cached": "/data/media-library/STRM/poster.jpg",  # Must be stripped!
                "private_note": "192.168.99.88",  # Must be stripped!
                "aliases": ["星际启示录"],
            },
            ensure_ascii=False,
        ),
    )
    person = MediaPerson(
        tmdb_id="10297",
        name="马修·麦康纳",
        profile_path="/data/media-library/STRM/actor.jpg",  # Multi-segment local path must be stripped!
    )
    session.add_all(
        [
            movie,
            person,
            MediaItem(
                title="电影合集 - https://t.me/spam_channel/99",
                media_type=MediaType.movie,
                tmdb_id=None,  # Unmatched raw channel post must be excluded!
                overview="[CloudSaver/raw] https://pan.baidu.com/s/123456?pwd=abcd",
                status=ItemStatus.active,
            ),
        ]
    )
    await session.flush()

    session.add(
        MediaCredit(
            media_item_id=movie.id,
            person_id=person.tmdb_id,
            credit_type="cast",
            role_name="Cooper",
            display_order=0,
        )
    )

    mf = MediaFile(
        media_item_id=movie.id,
        filename="Interstellar.2014.2160p.BluRay.REMUX.mkv",
        logical_path="/data/media-library/STRM/电影/美国/星际穿越 (2014)/星际穿越.strm",  # Must NOT export!
        file_size=74 * 1024**3,
        resolution="2160p / 4K",
        codec="H.265/HEVC",
        hdr_type="HDR10",
        health_detail="http://192.168.99.88:8080/api?play_token=TEST_PLAY_TOKEN",  # Must NOT export!
        status=ItemStatus.active,
    )
    session.add(mf)
    await session.flush()

    src = MediaSource(
        media_file_id=mf.id,
        provider="quark",
        source_channel="operator-verified:private-ch",  # Must NOT export!
        share_url="https://pan.quark.cn/s/abc123def456?entry=private&token=SHOULD_STRIP",
        share_id="abc123def456",
        share_file_id="fid_pub_001",
        priority=1,
        status=SourceStatus.available,
    )
    session.add(src)
    await session.flush()

    # Private personal copy and playback log that must NEVER enter snapshot
    session.add_all(
        [
            PersonalCopy(
                media_file_id=mf.id,
                source_id=src.id,
                quark_file_id="MY_PERSONAL_QUARK_FID_SECRET",
                quark_path="/我的网盘/私密缓存/test.mkv",
                status=CopyStatus.ready,
            ),
            PlaybackLog(
                media_file_id=mf.id,
                status=PlaybackStatus.redirect,
                client_ip="192.168.99.55",
                message="user watched privately",
            ),
            CatalogTarget(
                media_type=MediaType.movie,
                tmdb_id="157336",
                title="星际穿越",
                year=2014,
                source="douban_top250",
                source_rank=8,
                collection_ranks=json.dumps({"douban_top250": 8}),
                status=CatalogTargetStatus.matched,
                matched_media_item_id=movie.id,
            ),
            SearchIndexEntry(
                share_url="https://pan.quark.cn/s/idx777888999?ref=leak",
                raw_title="[CloudSaver/ch1] 星际穿越 2014 4K REMUX https://t.me/spam_group https://pan.baidu.com/s/abc",
                normalized_text="星际穿越20144kremux",
                year=2014,
                quality_score=5400000,
                status="available",
            ),
        ]
    )
    await session.commit()

    out = tmp_path / "test.swsnap.gz"
    secrets = await collect_environment_secrets(session)
    summary = await export_catalog_snapshot(
        session, out, scope="full", forbidden_literals=secrets
    )
    assert summary.counts["media_item"] == 1
    assert summary.counts["media_file"] == 1
    assert summary.counts["media_source"] == 1
    assert summary.counts["catalog_target"] == 1
    assert summary.counts["search_index"] == 1

    # Strict audit must pass with 0 findings
    audit = audit_snapshot_archive(out, forbidden_literals=secrets)
    assert audit.passed, audit.findings

    # Inspect raw decompressed text to verify zero leakage of any private detail
    raw_text = gzip.open(out, "rt", encoding="utf-8").read()
    for forbidden in (
        "synthetic_pus_999999",
        "synthetic_puus_888888",
        "TEST_PLAY_TOKEN",
        "MY_PERSONAL_QUARK_FID_SECRET",
        "192.168.99",
        "/home/exampleuser",
        "SHOULD_STRIP",
        "operator-verified",
        "artwork_cached",
        "user watched privately",
        "admin123",
        "/data/media-library",
        "t.me/spam",
        "pan.baidu.com",
        "[CloudSaver/",
    ):
        assert forbidden not in raw_text

    # Verify share_url was normalized cleanly without query parameters
    assert "https://pan.quark.cn/s/abc123def456" in raw_text
    assert "https://pan.quark.cn/s/idx777888999" in raw_text

    # Wipe public tables and test clean idempotent round-trip import
    for model in (SearchIndexEntry, CatalogTarget, MediaCredit, MediaSource, PersonalCopy, MediaFile, MediaEpisode, MediaItem, MediaPerson):
        await session.execute(delete(model))
    await session.commit()

    imported = await import_catalog_snapshot(session, out)
    await session.commit()
    assert imported["media_item"] == 1
    assert imported["media_person"] == 1
    assert imported["media_credit"] == 1
    assert imported["media_file"] == 1
    assert imported["media_source"] == 1
    assert imported["catalog_target"] == 1
    assert imported["search_index"] == 1

    restored_item = (await session.scalars(select(MediaItem))).one()
    assert restored_item.title == "星际穿越"
    assert restored_item.poster_path == "/gEU2QniE6E77NI6lCU6MxlNBvIx.jpg"
    assert restored_item.backdrop_path is None  # Local host path was stripped
    restored_person = (await session.scalars(select(MediaPerson))).one()
    assert restored_person.profile_path is None  # Multi-segment local path was stripped

    # Second import must be idempotent (0 duplicate inserts)
    imported_again = await import_catalog_snapshot(session, out)
    assert imported_again["media_item"] == 0
    assert imported_again["media_file"] == 0
    assert imported_again["media_source"] == 0


def test_audit_detects_leaked_secrets_and_private_ips(tmp_path: Path):
    """Negative test: prove audit_snapshot_archive catches real leaks."""
    bad = tmp_path / "bad.swsnap.gz"
    lines = [
        json.dumps({"record_type": "manifest", "data": {"version": 1}}),
        json.dumps({"record_type": "media_item", "data": {"title": "http://192.168.0.99:8080"}}),
        json.dumps({"record_type": "media_source", "data": {"share_url": "https://pan.quark.cn/s/x?play_token=leak123"}}),
        json.dumps({"record_type": "admin_user", "data": {"username": "root"}}),
        json.dumps({"record_type": "media_item", "data": {"overview": "contains RUNTIME_SECRET_VAL_XYZ"}}),
    ]
    with gzip.open(bad, "wt", encoding="utf-8") as gz:
        gz.write("\n".join(lines) + "\n")

    report = audit_snapshot_archive(
        bad,
        forbidden_literals=[("synthetic_env_secret", "RUNTIME_SECRET_VAL_XYZ")],
    )
    assert not report.passed
    rules = {f.rule for f in report.findings}
    assert "pattern:private_ipv4_192" in rules
    assert "pattern:url_secret_param" in rules
    assert "disallowed_record_type:admin_user" in rules
    assert "env_secret:synthetic_env_secret" in rules
