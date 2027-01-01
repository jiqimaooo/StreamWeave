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


@pytest.mark.asyncio
async def test_proxy_ordered_collection_top250_reorders_paginates_and_prefixes():
    from internal.emby.collection_order import OrderedCollectionRule

    captured_params: list[dict[str, str]] = []
    # Upstream returns items out of Douban Top250 order (alphabetical / premiere date).
    upstream_items = [
        {"Id": "m_10", "Type": "Movie", "Name": "忠犬八公的故事", "ProviderIds": {"Tmdb": "28178"}},
        {"Id": "m_unknown", "Type": "Movie", "Name": "未排名测试片", "ProviderIds": {"Tmdb": "999999"}},
        {"Id": "m_5_new_id", "Type": "Movie", "Name": "千与千寻", "ProviderIds": {"Tmdb": "129"}},
        {"Id": "m_1", "Type": "Movie", "Name": "肖申克的救赎", "ProviderIds": {"Tmdb": "278"}},
        {"Id": "m_already", "Type": "Movie", "Name": "Top 2. 霸王别姬", "ProviderIds": {"Tmdb": "10997"}},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        captured_params.append(dict(request.url.params))
        if request.url.path == "/emby/Users/u1/Items":
            parent_id = request.url.params.get("ParentId")
            if parent_id == "col_top250":
                sort_by = request.url.params.get("SortBy", "")
                if "CommunityRating" in sort_by:
                    # Simulate Emby sorting by rating (e.g. m_10 first) and honoring client paging.
                    start = int(request.url.params.get("StartIndex", "0"))
                    limit = int(request.url.params.get("Limit", "50"))
                    rating_sorted = [upstream_items[0], upstream_items[3], upstream_items[2]]
                    return httpx.Response(
                        200,
                        json={
                            "Items": rating_sorted[start : start + limit],
                            "TotalRecordCount": len(rating_sorted),
                            "StartIndex": start,
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "Items": upstream_items,
                        "TotalRecordCount": len(upstream_items),
                        "StartIndex": 0,
                    },
                )
            if parent_id == "227066":
                return httpx.Response(
                    200,
                    json={"Items": [{"Id": "legacy-1", "Type": "Movie", "Name": "旧库电影"}], "TotalRecordCount": 1},
                )
        if request.url.path == "/emby/Users/u1/Items/m_1":
            return httpx.Response(
                200,
                json={"Id": "m_1", "Type": "Movie", "Name": "肖申克的救赎"},
            )
        return httpx.Response(404)

    top250_rule = OrderedCollectionRule(
        collection_id="col_top250",
        collection_name="豆瓣电影Top250",
        kind="douban_top250",
        title_prefix_template="Top {rank}. ",
        ranks={"m_1": 1, "m_already": 2, "m_5_old_id": 5, "m_10": 10},
        tmdb_ranks={"movie:278": 1, "movie:10997": 2, "movie:129": 5, "movie:28178": 10},
    )

    async def loader():
        return {"col_top250": top250_rule}

    app = create_app(
        upstream_url="http://emby.test:8096",
        transport=httpx.MockTransport(handler),
        collection_order_loader=loader,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://proxy.test",
        ) as client:
            # 1. SenPlayer default sort (SortBy=SortName&SortOrder=Ascending), page 1.
            r1 = await client.get(
                "/emby/Users/u1/Items",
                params={
                    "ParentId": "col_top250",
                    "SortBy": "SortName",
                    "SortOrder": "Ascending",
                    "StartIndex": "0",
                    "Limit": "3",
                },
            )
            assert r1.status_code == 200
            d1 = r1.json()
            assert d1["TotalRecordCount"] == 5
            assert d1["StartIndex"] == 0
            assert [it["Id"] for it in d1["Items"]] == ["m_1", "m_already", "m_5_new_id"]
            assert [it["Name"] for it in d1["Items"]] == [
                "Top 1. 肖申克的救赎",
                "Top 2. 霸王别姬",
                "Top 5. 千与千寻",
            ]
            # Upstream must have requested full window and ProviderIds.
            assert captured_params[-1]["StartIndex"] == "0"
            assert int(captured_params[-1]["Limit"]) >= 1000
            assert "ProviderIds" in captured_params[-1]["Fields"]

            # 2. Page 2 via Emby Web default sort (PremiereDate,ProductionYear,SortName).
            r2 = await client.get(
                "/emby/Users/u1/Items",
                params={
                    "ParentId": "col_top250",
                    "SortBy": "PremiereDate,ProductionYear,SortName",
                    "SortOrder": "Ascending",
                    "StartIndex": "3",
                    "Limit": "2",
                },
            )
            assert r2.status_code == 200
            d2 = r2.json()
            assert d2["TotalRecordCount"] == 5
            assert d2["StartIndex"] == 3
            assert [it["Id"] for it in d2["Items"]] == ["m_10", "m_unknown"]
            assert [it["Name"] for it in d2["Items"]] == ["Top 10. 忠犬八公的故事", "未排名测试片"]

            # 3. User manually switches to rating sort: preserve upstream order & paging, keep Top labels.
            r3 = await client.get(
                "/emby/Users/u1/Items",
                params={
                    "ParentId": "col_top250",
                    "SortBy": "CommunityRating,SortName",
                    "SortOrder": "Descending",
                    "StartIndex": "0",
                    "Limit": "2",
                },
            )
            assert r3.status_code == 200
            d3 = r3.json()
            assert [it["Id"] for it in d3["Items"]] == ["m_10", "m_1"]
            assert [it["Name"] for it in d3["Items"]] == ["Top 10. 忠犬八公的故事", "Top 1. 肖申克的救赎"]
            assert captured_params[-1]["Limit"] == "2"

            # 4. Individual movie detail endpoint must NOT be prefixed (primary library stays clean).
            r4 = await client.get("/emby/Users/u1/Items/m_1")
            assert r4.status_code == 200
            assert r4.json()["Name"] == "肖申克的救赎"

            # 5. Unregistered ParentId (e.g. legacy Top250 library) passes straight through untouched.
            r5 = await client.get(
                "/emby/Users/u1/Items",
                params={"ParentId": "227066", "SortBy": "SortName", "SortOrder": "Ascending"},
            )
            assert r5.status_code == 200
            assert r5.json()["Items"][0]["Name"] == "旧库电影"


@pytest.mark.asyncio
async def test_proxy_ordered_collection_douban_wish_reorders_without_prefix_and_passes_custom_sort():
    from internal.emby.collection_order import OrderedCollectionRule

    upstream_items = [
        {"Id": "w_old", "Type": "Movie", "Name": "沙丘", "ProviderIds": {"Tmdb": "438631"}},
        {"Id": "w_mid", "Type": "Movie", "Name": "沙丘2", "ProviderIds": {"Tmdb": "693134"}},
        {"Id": "w_new", "Type": "Series", "Name": "信号", "ProviderIds": {"Tmdb": "65770"}},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/emby/Users/u1/Items" and request.url.params.get("ParentId") == "col_wish":
            return httpx.Response(200, json={"Items": upstream_items, "TotalRecordCount": 3})
        return httpx.Response(404)

    wish_rule = OrderedCollectionRule(
        collection_id="col_wish",
        collection_name="豆瓣想看",
        kind="douban_wish",
        title_prefix_template="",
        ranks={"w_new": 1, "w_mid": 2, "w_old": 3},
        tmdb_ranks={"tv:65770": 1, "movie:693134": 2, "movie:438631": 3},
    )

    async def loader():
        return {"col_wish": wish_rule}

    app = create_app(
        upstream_url="http://emby.test:8096",
        transport=httpx.MockTransport(handler),
        collection_order_loader=loader,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://proxy.test",
        ) as client:
            # Default sort reorders newest wish first with clean original names.
            r1 = await client.get(
                "/emby/Users/u1/Items",
                params={"ParentId": "col_wish", "SortBy": "SortName", "SortOrder": "Ascending"},
            )
            assert r1.status_code == 200
            items1 = r1.json()["Items"]
            assert [it["Id"] for it in items1] == ["w_new", "w_mid", "w_old"]
            assert [it["Name"] for it in items1] == ["信号", "沙丘2", "沙丘"]

            # Explicit descending sort bypasses proxy reordering.
            r2 = await client.get(
                "/emby/Users/u1/Items",
                params={"ParentId": "col_wish", "SortBy": "SortName", "SortOrder": "Descending"},
            )
            assert r2.status_code == 200
            assert [it["Id"] for it in r2.json()["Items"]] == ["w_old", "w_mid", "w_new"]


