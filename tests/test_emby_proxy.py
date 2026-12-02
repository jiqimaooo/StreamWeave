"""Tests for the transparent Emby playback-history deduplication proxy."""

from __future__ import annotations

import json

import httpx
import pytest

from apps.emby_proxy.main import (
    _SecretQueryRedactingFilter,
    create_app,
    deduplicate_emby_payload,
    prepare_dedup_query,
    redact_sensitive_query,
    should_deduplicate_request,
)


def test_should_deduplicate_only_global_playback_endpoints():
    assert should_deduplicate_request("GET", "/emby/Users/u1/Items/Resume", [])
    assert should_deduplicate_request("GET", "/Users/u1/Items/Resume", [])
    assert should_deduplicate_request("GET", "/emby/Shows/NextUp", [("UserId", "u1")])
    assert should_deduplicate_request(
        "GET",
        "/emby/Users/u1/Items",
        [("Filters", "IsResumable"), ("Recursive", "true")],
    )
    assert should_deduplicate_request(
        "GET",
        "/emby/Users/u1/Items",
        [("SortBy", "DatePlayed"), ("Recursive", "true")],
    )
    # Single-library browsing must NOT be intercepted.
    assert not should_deduplicate_request(
        "GET",
        "/emby/Users/u1/Items",
        [("ParentId", "227066"), ("SortBy", "DatePlayed")],
    )
    assert not should_deduplicate_request(
        "GET",
        "/emby/Users/u1/Items",
        [("IncludeItemTypes", "Movie"), ("SortBy", "SortName")],
    )
    assert not should_deduplicate_request("POST", "/emby/Users/u1/Items/Resume", [])


def test_deduplicate_prefers_primary_library_and_keeps_recency_slot():
    payload = {
        "Items": [
            # Featured chart item arrives first; primary item arrives second.
            {
                "Id": "411958",
                "Type": "Movie",
                "Name": "Top 1. 肖申克的救赎",
                "ProviderIds": {"Tmdb": "278", "streamweave": "qmi_21cea930"},
                "Path": "/media/STRM/豆瓣电影Top250/001. 肖申克的救赎 (1994)/Top 001. 肖申克的救赎.1994.strm",
            },
            {
                "Id": "412439",
                "Type": "Episode",
                "SeriesName": "脱口秀和Ta的朋友们",
                "ParentIndexNumber": 3,
                "IndexNumber": 1,
                "Name": "第1期上",
                "ProviderIds": {"Tmdb": "7331644", "streamweave": "qme_6063805f"},
                "Path": "/media/STRM/综艺/中国/脱口秀和Ta的朋友们 (2024)/Season 3/脱口秀和Ta的朋友们.2024.S03E01.strm",
            },
            {
                "Id": "227579",
                "Type": "Movie",
                "Name": "肖申克的救赎",
                "ProviderIds": {"Tmdb": "278", "streamweave": "qmi_21cea930"},
                "Path": "/media/STRM/电影/美国/肖申克的救赎 (1994)/肖申克的救赎.1994.strm",
            },
            {
                "Id": "412131",
                "Type": "Episode",
                "SeriesName": "脱口秀和Ta的朋友们",
                "ParentIndexNumber": 3,
                "IndexNumber": 1,
                "Name": "第1期上",
                "ProviderIds": {"Tmdb": "7331644", "streamweave": "qme_6063805f"},
                "Path": "/media/STRM/豆瓣热门综艺/013. 脱口秀和Ta的朋友们 (2024)/Season 3/脱口秀和Ta的朋友们.2024.S03E01.strm",
            },
            # Different episode of the same show must be preserved.
            {
                "Id": "412440",
                "Type": "Episode",
                "SeriesName": "脱口秀和Ta的朋友们",
                "ParentIndexNumber": 3,
                "IndexNumber": 2,
                "Name": "第1期下",
                "ProviderIds": {"Tmdb": "7331645", "streamweave": "qme_60638060"},
                "Path": "/media/STRM/综艺/中国/脱口秀和Ta的朋友们 (2024)/Season 3/脱口秀和Ta的朋友们.2024.S03E02.strm",
            },
        ],
        "TotalRecordCount": 5,
    }

    result, removed = deduplicate_emby_payload(payload)
    assert removed == 2
    assert result["TotalRecordCount"] == 3
    assert [row["Id"] for row in result["Items"]] == ["227579", "412439", "412440"]


def test_prepare_dedup_query_appends_fields_and_boosts_first_page_limit():
    params, orig_limit = prepare_dedup_query(
        [("Recursive", "true"), ("Fields", "BasicSyncInfo"), ("Limit", "12")]
    )
    assert orig_limit == 12
    mapped = dict(params)
    assert mapped["Fields"] == "BasicSyncInfo,ProviderIds,Path"
    assert int(mapped["Limit"]) == 34


@pytest.mark.asyncio
async def test_proxy_http_end_to_end_deduplicates_resume_and_streams_other_paths():
    captured_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_queries.append(f"{request.method} {request.url.path}?{request.url.query.decode()}")
        if request.url.path == "/emby/Users/u1/Items/Resume":
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "Id": "main-1",
                            "Type": "Movie",
                            "Name": "千与千寻",
                            "ProviderIds": {"Tmdb": "129"},
                            "Path": "/media/STRM/电影/日本/千与千寻 (2001)/千与千寻.2001.strm",
                        },
                        {
                            "Id": "top-1",
                            "Type": "Movie",
                            "Name": "Top 5. 千与千寻",
                            "ProviderIds": {"Tmdb": "129"},
                            "Path": "/media/STRM/豆瓣电影Top250/005. 千与千寻 (2001)/Top 005. 千与千寻.2001.strm",
                        },
                        {
                            "Id": "main-2",
                            "Type": "Movie",
                            "Name": "星际穿越",
                            "ProviderIds": {"Tmdb": "157336"},
                            "Path": "/media/STRM/电影/美国/星际穿越 (2014)/星际穿越.2014.strm",
                        },
                    ],
                    "TotalRecordCount": 3,
                },
            )
        if request.url.path == "/System/Ping":
            return httpx.Response(200, text="Emby Server")
        return httpx.Response(404)

    app = create_app(
        upstream_url="http://emby.test:8096",
        transport=httpx.MockTransport(handler),
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://proxy.test",
        ) as client:
            r1 = await client.get(
                "/emby/Users/u1/Items/Resume",
                params={"Recursive": "true", "Limit": "2"},
            )
            assert r1.status_code == 200
            data = r1.json()
            assert data["TotalRecordCount"] == 2
            assert [it["Id"] for it in data["Items"]] == ["main-1", "main-2"]
            assert "ProviderIds" in captured_queries[0]
            assert "Path" in captured_queries[0]

            r2 = await client.get("/System/Ping")
            assert r2.status_code == 200
            assert r2.text == "Emby Server"


def test_log_filter_redacts_api_key_and_tokens():
    import logging

    raw = "/embywebsocket?api_key=secret123&X-Emby-Token=tok456&deviceId=dev-1"
    redacted = redact_sensitive_query(raw)
    assert "secret123" not in redacted
    assert "tok456" not in redacted
    assert "api_key=REDACTED" in redacted
    assert "X-Emby-Token=REDACTED" in redacted
    assert "deviceId=dev-1" in redacted

    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("127.0.0.1:1234", "GET", raw, "1.1", 200),
        exc_info=None,
    )
    assert _SecretQueryRedactingFilter().filter(record) is True
    rendered = record.getMessage()
    assert "secret123" not in rendered
    assert "tok456" not in rendered
    assert "api_key=REDACTED" in rendered

