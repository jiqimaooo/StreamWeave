"""Tests for P1 features: Quark QR login, multi-channel notifications, and onboarding."""

from __future__ import annotations

import httpx
import pytest

from adapters.quark.qr_login import QuarkQRLoginManager, build_quark_qr_url
from internal.common.qrcode_svg import encode_qr_matrix, render_qr_svg, render_qr_svg_data_url
from internal.db.models import SearchSourceChannel, SystemSetting
from internal.incidents import (
    build_channel_request,
    is_quark_auth_error,
    notification_config,
    record_quark_cookie_expired,
    save_notification_config,
    send_ingest_summary_notification,
    send_test_notification,
)


def test_qr_svg_renderer_encodes_quark_url_cleanly():
    url = build_quark_qr_url("sta3463332191cxh6q9yh8prbsk734nb")
    matrix = encode_qr_matrix(url)
    assert len(matrix) == len(matrix[0])
    assert len(matrix) >= 45  # Version 7+ for ~196-byte Quark URL
    svg = render_qr_svg(url)
    assert svg.startswith("<svg ") and "</svg>" in svg
    data_url = render_qr_svg_data_url(url)
    assert data_url.startswith("data:image/svg+xml;base64,")


@pytest.mark.asyncio
async def test_quark_qr_login_manager_full_lifecycle():
    poll_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_calls
        if request.url.path == "/cas/ajax/getTokenForQrcodeLogin":
            return httpx.Response(
                200,
                json={
                    "status": 2000000,
                    "message": "ok",
                    "data": {"members": {"token": "tok_demo_1234567890abcdef"}},
                },
                headers=[
                    ("Set-Cookie", "_UP_28A_52_=val_a; Path=/; Domain=.quark.cn"),
                    ("Set-Cookie", "_UP_28A_52_=val_b; Path=/; Domain=uop.quark.cn"),
                ],
            )
        if request.url.path == "/cas/ajax/getServiceTicketByQrcodeToken":
            poll_calls += 1
            if poll_calls == 1:
                return httpx.Response(
                    200,
                    json={"status": 50004001, "message": "Query result is empty"},
                    headers=[("Set-Cookie", "_UP_28A_52_=val_c; Path=/; Domain=uop.quark.cn")],
                )
            return httpx.Response(
                200,
                json={
                    "status": 2000000,
                    "message": "ok",
                    "data": {"members": {"service_ticket": "st_demo_ticket_001"}},
                },
            )
        if request.url.path == "/account/info":
            return httpx.Response(
                200,
                json={"success": True, "data": {"nickname": "测试用户"}},
                headers={"Set-Cookie": "__pus=pus_val_1; Path=/; Domain=.quark.cn"},
            )
        if request.url.path == "/1/clouddrive/file/sort":
            return httpx.Response(
                200,
                json={"status": 200, "code": 0, "data": {"list": []}},
                headers={"Set-Cookie": "__puus=puus_val_2; Path=/; Domain=.quark.cn"},
            )
        return httpx.Response(404)

    mgr = QuarkQRLoginManager(transport=httpx.MockTransport(handler))
    sess = await mgr.start_session()
    assert sess.session_id
    assert sess.qr_svg_data_url.startswith("data:image/svg+xml;base64,")

    p1 = await mgr.poll_session(sess.session_id)
    assert p1.status == "pending"

    p2 = await mgr.poll_session(sess.session_id)
    assert p2.status == "confirmed"
    assert p2.nickname == "测试用户"
    assert p2.cookie and "__pus=pus_val_1" in p2.cookie
    assert "__puus=puus_val_2" in p2.cookie

    # Session is consumed once confirmed.
    p3 = await mgr.poll_session(sess.session_id)
    assert p3.status == "expired"


@pytest.mark.asyncio
async def test_multi_channel_notifications_and_quark_auth_incident(session):
    # 1. Telegram channel payload & test delivery
    await save_notification_config(
        session,
        enabled=True,
        channel_type="telegram",
        telegram_bot_token="12345:TEST_BOT_TOKEN",
        telegram_chat_id="-100999888",
        notify_on_ingest=True,
    )
    cfg = await notification_config(session)
    assert cfg["channel_type"] == "telegram"
    assert cfg["notify_on_ingest"] is True

    captured: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json as _json
        captured.append((str(request.url), _json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json={"ok": True})

    res = await send_test_notification(session, transport=httpx.MockTransport(handler))
    assert res["ok"] is True
    assert "/bot12345:TEST_BOT_TOKEN/sendMessage" in captured[0][0]
    assert captured[0][1]["chat_id"] == "-100999888"

    sent = await send_ingest_summary_notification(
        session,
        titles=["后会友期", "现在就出发"],
        total_new=2,
        transport=httpx.MockTransport(handler),
    )
    assert sent is True
    assert "后会友期" in captured[1][1]["text"]

    # 2. Feishu and WeCom payload formats
    feishu_url, feishu_body, _ = build_channel_request(
        {"channel_type": "feishu", "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/demo"},
        event="streamweave.incident",
        title="测试告警",
        message="内容",
        severity="error",
    )
    assert feishu_url.startswith("https://open.feishu.cn/")
    assert feishu_body["msg_type"] == "text"

    wecom_url, wecom_body, _ = build_channel_request(
        {"channel_type": "wecom", "webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=demo"},
        event="streamweave.incident",
        title="测试告警",
        message="内容",
        severity="warning",
    )
    assert wecom_url.startswith("https://qyapi.weixin.qq.com/")
    assert wecom_body["msg_type"] == "markdown"

    # 3. Quark cookie expiry detection & incident recording
    assert is_quark_auth_error("HTTP 401 Unauthorized")
    assert is_quark_auth_error("Quark error code:31001 未登录")
    assert not is_quark_auth_error("HTTP 502 Bad Gateway")

    inc = await record_quark_cookie_expired(session, "HTTP 401 token=secret_abc")
    assert inc.kind == "quark_auth"
    assert inc.action_path == "/settings?section=quark"
    assert "secret_abc" not in inc.message


@pytest.mark.asyncio
async def test_onboarding_endpoint_tracks_readiness(client, auth_headers, session, monkeypatch):
    from internal.config.settings import get_settings
    from internal.security.auth import encrypt_secret

    monkeypatch.setenv("TMDB_API_KEY", "")
    monkeypatch.setenv("TMDB_READ_ACCESS_TOKEN", "")
    monkeypatch.setenv("EMBY_API_KEY", "")
    get_settings.cache_clear()

    r1 = await client.get("/api/v1/dashboard/onboarding", headers=auth_headers)
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["total"] == 4
    # In test fixture QUARK_ADAPTER_MODE=mock so quark step starts ready
    by_key = {s["key"]: s for s in d1["steps"]}
    assert by_key["quark"]["ready"] is True
    assert by_key["tmdb"]["ready"] is False
    assert by_key["emby"]["ready"] is False
    assert by_key["search_sources"]["ready"] is False
    assert d1["all_ready"] is False

    session.add_all(
        [
            SystemSetting(key="tmdb_api_key", value=encrypt_secret("demo-tmdb-key"), is_secret=True),
            SystemSetting(key="emby_url", value="http://emby:8096", is_secret=False),
            SystemSetting(key="emby_api_key", value=encrypt_secret("demo-emby-key"), is_secret=True),
            SearchSourceChannel(provider="telegram", channel_id="demo_ch", name="Demo Channel", enabled=True),
        ]
    )
    await session.commit()

    r2 = await client.get("/api/v1/dashboard/onboarding", headers=auth_headers)
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["completed"] == 4
    assert d2["all_ready"] is True


@pytest.mark.asyncio
async def test_quark_qr_and_notification_routes(client, auth_headers, monkeypatch):
    from apps.api.routes import settings as settings_route

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/cas/ajax/getTokenForQrcodeLogin":
            return httpx.Response(
                200,
                json={"status": 2000000, "message": "ok", "data": {"members": {"token": "demo-token-0001"}}},
            )
        if request.url.path == "/cas/ajax/getServiceTicketByQrcodeToken":
            return httpx.Response(
                200,
                json={"status": 2000000, "message": "ok", "data": {"members": {"service_ticket": "st_route_999"}}},
            )
        if request.url.path == "/account/info":
            return httpx.Response(
                200,
                json={"success": True, "data": {"nickname": "路由测试号"}},
                headers={"Set-Cookie": "__pus=route_pus; Path=/; Domain=.quark.cn"},
            )
        if request.url.path == "/1/clouddrive/file/sort":
            return httpx.Response(
                200,
                json={"status": 200, "code": 0, "data": {"list": []}},
                headers={"Set-Cookie": "__puus=route_puus; Path=/; Domain=.quark.cn"},
            )
        return httpx.Response(404)

    mgr = QuarkQRLoginManager(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(settings_route, "quark_qr_manager", mgr)

    start_resp = await client.post("/api/v1/settings/quark/qr/start", headers=auth_headers)
    assert start_resp.status_code == 200
    start_data = start_resp.json()
    assert start_data["qr_svg_data_url"].startswith("data:image/svg+xml;base64,")

    poll_resp = await client.get(f"/api/v1/settings/quark/qr/{start_data['session_id']}", headers=auth_headers)
    assert poll_resp.status_code == 200
    poll_data = poll_resp.json()
    assert poll_data["status"] == "confirmed"
    assert poll_data["configured"] is True
    assert "route_pus" not in poll_resp.text and "route_puus" not in poll_resp.text

    put_resp = await client.put(
        "/api/v1/incidents/notifications",
        headers=auth_headers,
        json={
            "enabled": True,
            "channel_type": "telegram",
            "telegram_bot_token": "00000:demo_bot_token",
            "telegram_chat_id": "-100123456",
            "notify_on_ingest": True,
        },
    )
    assert put_resp.status_code == 200
    put_data = put_resp.json()
    assert put_data["channel_type"] == "telegram"
    assert put_data["telegram_configured"] is True
    assert put_data["configured"] is True
    assert put_data["notify_on_ingest"] is True
    assert "demo_bot_token" not in put_resp.text

