from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select

from internal.config.settings import Settings
from internal.db.models import AuditLog, SystemSetting
from internal.emby.bootstrap import (
    EmbyBootstrapError,
    EmbyBootstrapResult,
    bootstrap_emby,
)
from internal.emby.client import EmbyClient
from internal.security.auth import decrypt_secret


FAKE_EMBY_NEW_KEY = "emby_test_key_" + "1" * 18
FAKE_EMBY_OLD_KEY = "emby_test_key_" + "9" * 18
FAKE_EMBY_API_KEY = "emby_test_key_" + "7" * 18


def _make_fake_emby_transport(*, initialized: bool = False, pre_existing_key: str = ""):
    state = {
        "initialized": initialized,
        "admin_user": "admin" if initialized else "",
        "admin_pass": "secret123" if initialized else "",
        "wizard_steps": [],
        "keys": [{"AppName": "StreamWeave", "AccessToken": pre_existing_key}] if pre_existing_key else [],
        "logged_out": 0,
        "virtual_folders": [],
        "refreshed": 0,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method

        if path == "/emby/System/Info/Public":
            return httpx.Response(200, json={"ServerName": "TestEmby", "Version": "4.9.5.0"})

        if path == "/emby/Startup/Configuration":
            if method == "GET":
                if state["initialized"]:
                    return httpx.Response(401)
                return httpx.Response(200, json={"UICulture": "en-us"})
            if method == "POST":
                state["wizard_steps"].append("configuration")
                return httpx.Response(204)

        if path == "/emby/Startup/User" and method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            state["admin_user"] = body["Name"]
            state["admin_pass"] = body["Password"]
            state["wizard_steps"].append("user")
            return httpx.Response(200, json={"Name": body["Name"]})

        if path == "/emby/Startup/RemoteAccess" and method == "POST":
            state["wizard_steps"].append("remote")
            return httpx.Response(204)

        if path == "/emby/Startup/Complete" and method == "POST":
            state["initialized"] = True
            state["wizard_steps"].append("complete")
            return httpx.Response(204)

        if path == "/emby/Users/AuthenticateByName" and method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            if body.get("Username") == "guest" and body.get("Pw") == "guest":
                return httpx.Response(
                    200,
                    json={
                        "AccessToken": "guest-session-token",
                        "User": {"Name": "guest", "Policy": {"IsAdministrator": False}},
                    },
                )
            if body.get("Username") == state["admin_user"] and body.get("Pw") == state["admin_pass"]:
                return httpx.Response(
                    200,
                    json={
                        "AccessToken": "admin-session-token",
                        "User": {"Name": state["admin_user"], "Policy": {"IsAdministrator": True}},
                    },
                )
            return httpx.Response(401)

        if path == "/emby/Auth/Keys":
            if request.headers.get("X-Emby-Token") != "admin-session-token":
                return httpx.Response(401)
            if method == "GET":
                return httpx.Response(200, json={"Items": state["keys"], "TotalRecordCount": len(state["keys"])})
            if method == "POST":
                app_name = request.url.params.get("App") or "StreamWeave"
                state["keys"].append({"AppName": app_name, "AccessToken": FAKE_EMBY_NEW_KEY})
                return httpx.Response(204)

        if path == "/emby/System/Info":
            token = request.headers.get("X-Emby-Token")
            if any(k["AccessToken"] == token for k in state["keys"]):
                return httpx.Response(200, json={"ServerName": "TestEmby", "Version": "4.9.5.0"})
            return httpx.Response(401)

        if path == "/emby/Sessions/Logout" and method == "POST":
            state["logged_out"] += 1
            return httpx.Response(204)

        if path == "/emby/Library/VirtualFolders":
            if method == "GET":
                return httpx.Response(200, json=state["virtual_folders"])
            if method == "POST":
                name = request.url.params.get("name") or ""
                ctype = request.url.params.get("collectionType") or "movies"
                loc = request.url.params.get("paths") or ""
                state["virtual_folders"].append(
                    {
                        "Name": name,
                        "ItemId": f"lib-{len(state['virtual_folders']) + 1}",
                        "CollectionType": ctype,
                        "Locations": [loc] if loc else [],
                    }
                )
                return httpx.Response(204)

        if path == "/emby/Library/Refresh" and method == "POST":
            state["refreshed"] += 1
            return httpx.Response(204)

        return httpx.Response(404)

    return httpx.MockTransport(handler), state


@pytest.mark.asyncio
async def test_bootstrap_emby_fresh_wizard_and_issue_key():
    transport, state = _make_fake_emby_transport(initialized=False)
    res = await bootstrap_emby(
        "http://emby:8096",
        username="admin",
        password="my-init-password",
        allow_wizard=True,
        transport=transport,
    )
    assert res.ok is True
    assert res.wizard_completed is True
    assert res.key_created is True
    assert res.api_key == FAKE_EMBY_NEW_KEY
    assert res.server_name == "TestEmby"
    assert res.version == "4.9.5.0"
    assert state["wizard_steps"] == ["configuration", "user", "remote", "complete"]
    assert state["logged_out"] == 1

    safe = res.to_safe_dict()
    assert "api_key" not in safe
    assert "password" not in safe
    assert "my-init-password" not in json.dumps(safe, ensure_ascii=False)
    assert res.api_key not in json.dumps(safe, ensure_ascii=False)


@pytest.mark.asyncio
async def test_bootstrap_emby_existing_reuses_key_and_rejects_bad_creds():
    transport, state = _make_fake_emby_transport(
        initialized=True,
        pre_existing_key=FAKE_EMBY_OLD_KEY,
    )

    # Wrong password -> clear Chinese error
    with pytest.raises(EmbyBootstrapError, match="用户名或密码错误"):
        await bootstrap_emby("http://emby:8096", username="admin", password="wrong", transport=transport)

    # Non-admin account -> rejected & logged out
    with pytest.raises(EmbyBootstrapError, match="不是 Emby 管理员"):
        await bootstrap_emby("http://emby:8096", username="guest", password="guest", transport=transport)
    assert state["logged_out"] == 1

    # Valid admin -> reuses existing StreamWeave key without creating duplicate
    res = await bootstrap_emby("http://emby:8096", username="admin", password="secret123", transport=transport)
    assert res.wizard_completed is False
    assert res.key_created is False
    assert res.api_key == FAKE_EMBY_OLD_KEY
    assert len(state["keys"]) == 1
    assert state["logged_out"] == 2


@pytest.mark.asyncio
async def test_emby_ensure_default_libraries_idempotent_and_collection_500_skip(tmp_path: Path):
    created_folders: list[dict] = []
    refreshed = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal refreshed
        p = request.url.path
        if p in {"/Library/VirtualFolders", "/emby/Library/VirtualFolders"}:
            if request.method == "GET":
                return httpx.Response(200, json=created_folders)
            if request.method == "POST":
                created_folders.append(
                    {
                        "Name": request.url.params.get("name"),
                        "ItemId": f"id-{len(created_folders) + 1}",
                        "CollectionType": request.url.params.get("collectionType"),
                        "Locations": [request.url.params.get("paths")],
                    }
                )
                return httpx.Response(204)
        if p in {"/Library/Refresh", "/emby/Library/Refresh"} and request.method == "POST":
            refreshed += 1
            return httpx.Response(204)
        if p.endswith("/Items") and request.method == "GET":
            return httpx.Response(200, json={"Items": []})
        if p.endswith("/Collections") and request.method == "POST":
            return httpx.Response(500, text="Object reference not set to an instance of an object.")
        if p.endswith("/Users") and request.method == "GET":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={})

    settings = Settings(
        emby_url="http://emby:8096",
        emby_api_key="test-key",
        media_library_path=str(tmp_path / "media-library"),
    )
    client = EmbyClient(settings)
    real_async_client = httpx.AsyncClient

    def _patched_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_async_client(*args, **kwargs)

    with (
        patch("internal.emby.client.httpx.AsyncClient", side_effect=_patched_client),
        patch.object(client, "sync_region_paths", new=AsyncMock(return_value={})),
        patch.object(client, "exclude_featured_libraries_from_search", new=AsyncMock(return_value={})),
        patch.object(client, "order_featured_libraries", new=AsyncMock(return_value={})),
    ):
        first = await client.ensure_default_libraries(refresh=True)
        assert first["ok"] is True
        assert len(first["created"]) == 7
        assert "电影" in first["created"]
        assert "电视剧" in first["created"]
        assert "豆瓣热门电影" in first["created"]
        assert first["refreshed"] is True
        assert refreshed == 1

        # Second call must be idempotent (0 newly created)
        second = await client.ensure_default_libraries(refresh=False)
        assert second["ok"] is True
        assert second["created"] == []
        assert len(second["existing"]) == 7

        # Empty collection creation returning 500 on fresh Emby must skip gracefully
        col_res = await client.sync_collection_items(
            collection_name="豆瓣想看 · admin",
            desired_item_ids=[],
            remove_candidate_ids=set(),
            allow_empty=True,
        )
        assert col_res["ok"] is False
        assert col_res.get("collection_id") is None
        assert col_res.get("skipped") is True


@pytest.mark.asyncio
async def test_settings_api_emby_auto_configure_and_ensure_libraries(client, auth_headers, session):
    fake_result = EmbyBootstrapResult(
        ok=True,
        emby_url="http://emby:8096",
        api_key=FAKE_EMBY_API_KEY,
        server_name="StreamWeaveEmby",
        version="4.9.5.0",
        username="admin",
        wizard_completed=True,
        key_created=True,
        message="已自动完成 Emby 首次初始化向导，已签发新的 StreamWeave 专属 API Key",
    )
    fake_libs = {
        "ok": True,
        "created": ["豆瓣热门电影", "电影", "电视剧"],
        "existing": [],
        "refreshed": False,
        "errors": [],
    }

    with (
        patch("apps.api.routes.settings.bootstrap_emby", new=AsyncMock(return_value=fake_result)),
        patch(
            "apps.api.routes.settings.EmbyClient.ensure_default_libraries",
            new=AsyncMock(return_value=fake_libs),
        ),
    ):
        resp = await client.post(
            "/api/v1/settings/emby/auto-configure",
            headers=auth_headers,
            json={
                "emby_url": "http://emby:8096",
                "username": "admin",
                "password": "ephemeral-password-never-stored",
                "ensure_libraries": True,
                "refresh_libraries": False,
            },
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["configured"] is True
    assert body["wizard_completed"] is True
    assert body["libraries"]["created"] == ["豆瓣热门电影", "电影", "电视剧"]
    assert FAKE_EMBY_API_KEY not in resp.text
    assert "ephemeral-password-never-stored" not in resp.text

    # Verify DB persisted encrypted API key and never persisted password
    session.expire_all()
    key_row = await session.get(SystemSetting, "emby_api_key")
    url_row = await session.get(SystemSetting, "emby_url")
    assert url_row is not None and url_row.value == "http://emby:8096"
    assert key_row is not None and key_row.is_secret is True
    assert key_row.value != FAKE_EMBY_API_KEY
    assert decrypt_secret(key_row.value) == FAKE_EMBY_API_KEY

    all_settings = (await session.scalars(select(SystemSetting))).all()
    for row in all_settings:
        assert "ephemeral-password-never-stored" not in (row.value or "")

    # Verify dedicated ensure-libraries endpoint works once API key is configured
    with patch(
        "apps.api.routes.settings.EmbyClient.ensure_default_libraries",
        new=AsyncMock(return_value={"ok": True, "created": [], "existing": ["电影"], "refreshed": True, "errors": []}),
    ):
        lib_resp = await client.post(
            "/api/v1/settings/emby/ensure-libraries",
            headers=auth_headers,
            json={"refresh": True},
        )
    assert lib_resp.status_code == 200
    assert lib_resp.json()["ok"] is True
    assert lib_resp.json()["refreshed"] is True

    audits = (await session.scalars(select(AuditLog))).all()
    actions = {a.action for a in audits}
    assert "emby.auto_configured" in actions
    assert "emby.ensure_libraries" in actions
