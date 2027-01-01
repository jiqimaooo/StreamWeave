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

            # Non-root collection must not reorder DateLastContentAdded descending queries.
            r3 = await client.get(
                "/emby/Users/u1/Items",
                params={
                    "ParentId": "col_wish",
                    "SortBy": "DateLastContentAdded,SortName",
                    "SortOrder": "Descending",
                },
            )
            assert r3.status_code == 200
            assert [it["Id"] for it in r3.json()["Items"]] == ["w_old", "w_mid", "w_new"]


@pytest.mark.asyncio
async def test_proxy_boxsets_root_reorders_home_row_and_latest_while_preserving_custom_sorts():
    from internal.emby.collection_order import BOXSETS_ROOT_ORDER_KIND, OrderedCollectionRule

    captured_requests: list[tuple[str, dict[str, str]]] = []
    # Upstream returns boxsets ordered by recent content update (Douban Wish pushed down to 4th).
    upstream_boxsets = [
        {"Id": "col_weekly", "Type": "BoxSet", "Name": "一周口碑电影榜"},
        {"Id": "col_tv", "Type": "BoxSet", "Name": "华语口碑剧集榜"},
        {"Id": "col_top250", "Type": "BoxSet", "Name": "豆瓣电影Top250"},
        {"Id": "col_wish", "Type": "BoxSet", "Name": "豆瓣想看"},
        {"Id": "col_other", "Type": "BoxSet", "Name": "未排名的自定义合集"},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append((request.url.path, dict(request.url.params)))
        if request.url.params.get("ParentId") == "view_boxsets":
            if request.url.path == "/emby/Users/u1/Items/Latest":
                return httpx.Response(200, json=upstream_boxsets)
            if request.url.path == "/emby/Users/u1/Items":
                limit = int(request.url.params.get("Limit", "100"))
                start = int(request.url.params.get("StartIndex", "0"))
                return httpx.Response(
                    200,
                    json={
                        "Items": upstream_boxsets[start : start + limit],
                        "TotalRecordCount": len(upstream_boxsets),
                        "StartIndex": start,
                    },
                )
        return httpx.Response(404)

    root_rule = OrderedCollectionRule(
        collection_id="view_boxsets",
        collection_name="合集",
        kind=BOXSETS_ROOT_ORDER_KIND,
        title_prefix_template="",
        ranks={"col_wish": 1, "col_top250": 2, "col_weekly": 3, "col_tv": 4},
        tmdb_ranks={},
    )

    async def loader():
        return {"view_boxsets": root_rule}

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
            # 1. SenPlayer home-screen horizontal row: DateLastContentAdded,SortName Descending + Limit=3.
            r_home = await client.get(
                "/emby/Users/u1/Items",
                params={
                    "ParentId": "view_boxsets",
                    "Recursive": "false",
                    "StartIndex": "0",
                    "Limit": "3",
                    "SortOrder": "Descending",
                    "SortBy": "DateLastContentAdded,SortName",
                    "IncludeItemTypes": "Series,Movie,Video,MusicVideo,MusicAlbum",
                },
            )
            assert r_home.status_code == 200
            d_home = r_home.json()
            assert d_home["TotalRecordCount"] == 5
            assert [it["Id"] for it in d_home["Items"]] == ["col_wish", "col_top250", "col_weekly"]
            assert int(captured_requests[-1][1]["Limit"]) >= 1000
            assert captured_requests[-1][1]["StartIndex"] == "0"

            # 2. Home-screen variant with DateLastContentAdded,DateCreated,SortName Descending.
            r_home2 = await client.get(
                "/emby/Users/u1/Items",
                params={
                    "ParentId": "view_boxsets",
                    "Recursive": "false",
                    "StartIndex": "0",
                    "Limit": "4",
                    "SortOrder": "Descending",
                    "SortBy": "DateLastContentAdded,DateCreated,SortName",
                },
            )
            assert r_home2.status_code == 200
            assert [it["Id"] for it in r_home2.json()["Items"]] == [
                "col_wish",
                "col_top250",
                "col_weekly",
                "col_tv",
            ]

            # 3. Emby Web / Infuse / VidHub style /Items/Latest row returns JSON list reordered & sliced.
            r_latest = await client.get(
                "/emby/Users/u1/Items/Latest",
                params={"ParentId": "view_boxsets", "Limit": "2"},
            )
            assert r_latest.status_code == 200
            assert [it["Id"] for it in r_latest.json()] == ["col_wish", "col_top250"]
            assert "StartIndex" not in captured_requests[-1][1]
            assert int(captured_requests[-1][1]["Limit"]) >= 1000

            # 4. Entering the Collections page (SortBy=SortName Ascending) stays ordered.
            r_enter = await client.get(
                "/emby/Users/u1/Items",
                params={
                    "ParentId": "view_boxsets",
                    "Recursive": "false",
                    "SortBy": "SortName",
                    "SortOrder": "Ascending",
                },
            )
            assert r_enter.status_code == 200
            assert [it["Id"] for it in r_enter.json()["Items"]] == [
                "col_wish",
                "col_top250",
                "col_weekly",
                "col_tv",
                "col_other",
            ]

            # 5. User manually choosing DateCreated Descending or SortName Descending bypasses reorder.
            for custom_sort in ("DateCreated", "SortName"):
                r_custom = await client.get(
                    "/emby/Users/u1/Items",
                    params={
                        "ParentId": "view_boxsets",
                        "SortBy": custom_sort,
                        "SortOrder": "Descending",
                        "Limit": "3",
                    },
                )
                assert r_custom.status_code == 200
                assert [it["Id"] for it in r_custom.json()["Items"]] == [
                    "col_weekly",
                    "col_tv",
                    "col_top250",
                ]


@pytest.mark.asyncio
async def test_proxy_wish_collection_isolation_and_display_name_rewrite():
    from internal.emby.collection_order import (
        BOXSETS_ROOT_ORDER_KIND,
        OrderedCollectionRule,
        WishCollectionOwner,
    )

    upstream_boxsets = [
        {"Id": "col_top250", "Type": "BoxSet", "Name": "豆瓣电影Top250", "Tags": []},
        {
            "Id": "col_wish_admin",
            "Type": "BoxSet",
            "Name": "豆瓣想看 · admin",
            "Tags": ["sw_wish_owner:u_admin"],
        },
        {
            "Id": "col_wish_ajun",
            "Type": "BoxSet",
            "Name": "豆瓣想看 · ajun",
            "Tags": ["sw_wish_owner:u_ajun"],
        },
        {"Id": "col_weekly", "Type": "BoxSet", "Name": "一周口碑电影榜", "Tags": []},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path in {"/emby/Users/u_admin/Items/col_wish_admin", "/emby/Users/u_ajun/Items/col_wish_admin"}:
            return httpx.Response(200, json=dict(upstream_boxsets[1]))
        if path in {"/emby/Users/u_admin/Items/col_wish_ajun", "/emby/Users/u_ajun/Items/col_wish_ajun"}:
            return httpx.Response(200, json=dict(upstream_boxsets[2]))
        if path.endswith("/Items/Latest") and request.url.params.get("ParentId") == "view_boxsets":
            return httpx.Response(200, json=list(upstream_boxsets))
        if path.endswith("/Items") and request.url.params.get("ParentId") == "view_boxsets":
            return httpx.Response(
                200,
                json={"Items": list(upstream_boxsets), "TotalRecordCount": len(upstream_boxsets), "StartIndex": 0},
            )
        if path.endswith("/Items") and request.url.params.get("ParentId") == "col_wish_admin":
            return httpx.Response(
                200,
                json={"Items": [{"Id": "m1", "Name": "沙丘"}], "TotalRecordCount": 1, "StartIndex": 0},
            )
        if path.endswith("/Items") and request.url.params.get("IncludeItemTypes") == "BoxSet":
            return httpx.Response(
                200,
                json={"Items": list(upstream_boxsets), "TotalRecordCount": len(upstream_boxsets), "StartIndex": 0},
            )
        if path == "/emby/Search/Hints":
            return httpx.Response(
                200,
                json={
                    "SearchHints": [
                        {"Id": "col_wish_admin", "ItemId": "col_wish_admin", "Type": "BoxSet", "Name": "豆瓣想看 · admin"},
                        {"Id": "col_wish_ajun", "ItemId": "col_wish_ajun", "Type": "BoxSet", "Name": "豆瓣想看 · ajun"},
                        {"Id": "col_top250", "ItemId": "col_top250", "Type": "BoxSet", "Name": "豆瓣电影Top250"},
                    ],
                    "TotalRecordCount": 3,
                },
            )
        return httpx.Response(404)

    root_rule = OrderedCollectionRule(
        collection_id="view_boxsets",
        collection_name="合集",
        kind=BOXSETS_ROOT_ORDER_KIND,
        title_prefix_template="",
        ranks={"col_wish_admin": 1, "col_wish_ajun": 1, "col_top250": 2, "col_weekly": 3},
        tmdb_ranks={},
    )
    owners_map = {
        "col_wish_admin": WishCollectionOwner(
            collection_id="col_wish_admin",
            owner_user_id="u_admin",
            display_name="豆瓣想看",
        ),
        "col_wish_ajun": WishCollectionOwner(
            collection_id="col_wish_ajun",
            owner_user_id="u_ajun",
            display_name="豆瓣想看",
        ),
    }

    async def order_loader():
        return {"view_boxsets": root_rule}

    async def owner_loader():
        return owners_map

    app = create_app(
        upstream_url="http://emby.test:8096",
        transport=httpx.MockTransport(handler),
        collection_order_loader=order_loader,
        wish_owner_loader=owner_loader,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://proxy.test",
        ) as client:
            # 1. Home row for admin: only admin's wish (renamed to 豆瓣想看) at position 1 + public collections.
            r_admin = await client.get(
                "/emby/Users/u_admin/Items",
                params={
                    "ParentId": "view_boxsets",
                    "SortBy": "DateLastContentAdded,SortName",
                    "SortOrder": "Descending",
                    "Limit": "10",
                },
            )
            assert r_admin.status_code == 200
            d_admin = r_admin.json()
            assert d_admin["TotalRecordCount"] == 3
            assert [it["Id"] for it in d_admin["Items"]] == ["col_wish_admin", "col_top250", "col_weekly"]
            assert d_admin["Items"][0]["Name"] == "豆瓣想看"

            # 2. Home row for ajun: only ajun's wish (renamed to 豆瓣想看) at position 1 + public collections.
            r_ajun = await client.get(
                "/emby/Users/u_ajun/Items",
                params={
                    "ParentId": "view_boxsets",
                    "SortBy": "DateLastContentAdded,SortName",
                    "SortOrder": "Descending",
                    "Limit": "10",
                },
            )
            assert r_ajun.status_code == 200
            d_ajun = r_ajun.json()
            assert d_ajun["TotalRecordCount"] == 3
            assert [it["Id"] for it in d_ajun["Items"]] == ["col_wish_ajun", "col_top250", "col_weekly"]
            assert d_ajun["Items"][0]["Name"] == "豆瓣想看"

            # 3. /Items/Latest for ajun also isolates & puts ajun's wish first.
            r_latest = await client.get(
                "/emby/Users/u_ajun/Items/Latest",
                params={"ParentId": "view_boxsets", "Limit": "5"},
            )
            assert r_latest.status_code == 200
            assert [(it["Id"], it["Name"]) for it in r_latest.json()] == [
                ("col_wish_ajun", "豆瓣想看"),
                ("col_top250", "豆瓣电影Top250"),
                ("col_weekly", "一周口碑电影榜"),
            ]

            # 4. Detail endpoint: own collection renamed to 豆瓣想看; other user's returns 404.
            r_own_detail = await client.get("/emby/Users/u_ajun/Items/col_wish_ajun")
            assert r_own_detail.status_code == 200
            assert r_own_detail.json()["Name"] == "豆瓣想看"

            r_other_detail = await client.get("/emby/Users/u_ajun/Items/col_wish_admin")
            assert r_other_detail.status_code == 404

            # 5. Child items of another user's wish collection return empty list for ajun.
            r_other_children = await client.get(
                "/emby/Users/u_ajun/Items",
                params={"ParentId": "col_wish_admin"},
            )
            assert r_other_children.status_code == 200
            assert r_other_children.json()["Items"] == []
            assert r_other_children.json()["TotalRecordCount"] == 0

            # 6. Search hints filter out other user's wish and rename own wish.
            r_hints = await client.get(
                "/emby/Search/Hints",
                params={"UserId": "u_ajun", "SearchTerm": "豆瓣"},
            )
            assert r_hints.status_code == 200
            hints = r_hints.json()
            assert hints["TotalRecordCount"] == 2
            assert [(h["Id"], h["Name"]) for h in hints["SearchHints"]] == [
                ("col_wish_ajun", "豆瓣想看"),
                ("col_top250", "豆瓣电影Top250"),
            ]

            # 7. Global BoxSet query without ParentId filters & renames cleanly.
            r_global_box = await client.get(
                "/emby/Users/u_admin/Items",
                params={"IncludeItemTypes": "BoxSet", "Recursive": "true"},
            )
            assert r_global_box.status_code == 200
            gbox = r_global_box.json()
            assert gbox["TotalRecordCount"] == 3
            assert {it["Id"] for it in gbox["Items"]} == {"col_wish_admin", "col_top250", "col_weekly"}
            wish_item = next(it for it in gbox["Items"] if it["Id"] == "col_wish_admin")
            assert wish_item["Name"] == "豆瓣想看"


@pytest.mark.asyncio
async def test_proxy_injects_empty_own_wish_boxset_hidden_by_emby():
    """Emby 4.9.x omits empty (ChildCount == 0) BoxSets from /Items listings; proxy must inject
    the current user's own empty Wish BoxSet at position 1 with display name '豆瓣想看'."""
    from internal.emby.collection_order import (
        BOXSETS_ROOT_ORDER_KIND,
        OrderedCollectionRule,
        WishCollectionOwner,
    )

    # Upstream listing omits col_wish_ajun because ChildCount == 0, while still returning admin's boxset + public ones.
    upstream_listed = [
        {"Id": "col_top250", "Type": "BoxSet", "Name": "豆瓣电影Top250", "Tags": []},
        {
            "Id": "col_wish_admin",
            "Type": "BoxSet",
            "Name": "豆瓣想看 · admin",
            "Tags": ["sw_wish_owner:u_admin"],
        },
        {"Id": "col_weekly", "Type": "BoxSet", "Name": "一周口碑电影榜", "Tags": []},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/Users/u_ajun/Items/col_wish_ajun":
            return httpx.Response(
                200,
                json={
                    "Id": "col_wish_ajun",
                    "ServerId": "srv1",
                    "Type": "BoxSet",
                    "IsFolder": True,
                    "Name": "豆瓣想看 · ajun",
                    "SortName": "豆瓣想看 · ajun",
                    "ChildCount": 0,
                    "ImageTags": {"Primary": "emerald_default_tag"},
                    "BackdropImageTags": [],
                    "PrimaryImageAspectRatio": 0.6667,
                },
            )
        if path.endswith("/Items") and request.url.params.get("ParentId") == "view_boxsets":
            return httpx.Response(
                200,
                json={"Items": list(upstream_listed), "TotalRecordCount": len(upstream_listed), "StartIndex": 0},
            )
        if path.endswith("/Items") and request.url.params.get("IncludeItemTypes") == "BoxSet":
            return httpx.Response(
                200,
                json={"Items": list(upstream_listed), "TotalRecordCount": len(upstream_listed), "StartIndex": 0},
            )
        return httpx.Response(404)

    root_rule = OrderedCollectionRule(
        collection_id="view_boxsets",
        collection_name="合集",
        kind=BOXSETS_ROOT_ORDER_KIND,
        title_prefix_template="",
        ranks={"col_wish_admin": 1, "col_wish_ajun": 1, "col_top250": 2, "col_weekly": 3},
        tmdb_ranks={},
    )
    owners_map = {
        "col_wish_admin": WishCollectionOwner(
            collection_id="col_wish_admin",
            owner_user_id="u_admin",
            display_name="豆瓣想看",
        ),
        "col_wish_ajun": WishCollectionOwner(
            collection_id="col_wish_ajun",
            owner_user_id="u_ajun",
            display_name="豆瓣想看",
        ),
    }

    async def order_loader():
        return {"view_boxsets": root_rule}

    async def owner_loader():
        return owners_map

    app = create_app(
        upstream_url="http://emby.test:8096",
        transport=httpx.MockTransport(handler),
        collection_order_loader=order_loader,
        wish_owner_loader=owner_loader,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://proxy.test",
        ) as client:
            # 1. SenPlayer home row for ajun injects empty col_wish_ajun at rank 1 and hides admin's wish.
            r_home = await client.get(
                "/emby/Users/u_ajun/Items",
                params={
                    "ParentId": "view_boxsets",
                    "SortBy": "DateLastContentAdded,SortName",
                    "SortOrder": "Descending",
                    "Limit": "10",
                },
            )
            assert r_home.status_code == 200
            d_home = r_home.json()
            assert d_home["TotalRecordCount"] == 3
            assert [it["Id"] for it in d_home["Items"]] == ["col_wish_ajun", "col_top250", "col_weekly"]
            assert d_home["Items"][0]["Name"] == "豆瓣想看"
            assert d_home["Items"][0]["ImageTags"]["Primary"] == "emerald_default_tag"
            assert d_home["Items"][0]["ChildCount"] == 0

            # 2. Global BoxSet listing also injects ajun's empty wish at index 0.
            r_box = await client.get(
                "/emby/Users/u_ajun/Items",
                params={"IncludeItemTypes": "BoxSet", "Recursive": "true"},
            )
            assert r_box.status_code == 200
            d_box = r_box.json()
            assert d_box["TotalRecordCount"] == 3
            assert d_box["Items"][0]["Id"] == "col_wish_ajun"
            assert d_box["Items"][0]["Name"] == "豆瓣想看"
            assert all(it["Id"] != "col_wish_admin" for it in d_box["Items"])





