"""Tests for Feishu long-connection codec, app notifications, repair outcomes, and interactive bot."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import select

from internal.db.models import (
    Incident,
    ItemStatus,
    MediaEpisode,
    MediaFile,
    MediaItem,
    MediaType,
    PlaybackRepairJob,
)
from internal.feishu.bot import FeishuBotDispatcher
from internal.feishu.client import _TOKEN_CACHE, build_notification_card, infer_receive_id_type
from internal.feishu.media import clear_feishu_media_caches
from internal.feishu.proto import (
    FRAME_TYPE_CONTROL,
    FRAME_TYPE_DATA,
    Frame,
    Header,
    decode_frame,
    encode_frame,
)
from internal.feishu.ws_client import FragmentAssembler
from internal.incidents import (
    bind_feishu_receive_target,
    deliver_notifications,
    issue_feishu_bind_code,
    issue_feishu_member_invite_code,
    notification_config,
    save_notification_config,
    send_ingest_summary_notification,
    send_repair_outcome_notification,
    send_test_notification,
)
from internal.playback.repair import _humanize_playback_reason, enqueue_playback_repair


def _walk_card_elements(node):
    """Yield every component dict recursively inside a Feishu Card JSON 2.0 payload."""
    if isinstance(node, dict):
        if "tag" in node:
            yield node
        for key in ("body", "elements", "columns", "actions"):
            child = node.get(key)
            if child is not None:
                yield from _walk_card_elements(child)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_card_elements(item)


def _card_markdown_text(card: dict) -> str:
    parts = [
        str(el.get("content") or "")
        for el in _walk_card_elements(card)
        if el.get("tag") == "markdown"
    ]
    return "\n".join(parts)


def _card_buttons(card: dict) -> list[dict]:
    return [el for el in _walk_card_elements(card) if el.get("tag") == "button"]


def _button_action_value(btn: dict) -> dict:
    behaviors = btn.get("behaviors") or []
    for beh in behaviors:
        if isinstance(beh, dict) and beh.get("type") == "callback" and isinstance(beh.get("value"), dict):
            return beh["value"]
    val = btn.get("value")
    return val if isinstance(val, dict) else {}


def _card_images(card: dict) -> list[dict]:
    return [el for el in _walk_card_elements(card) if el.get("tag") == "img"]


def test_pbbp2_frame_roundtrip_and_unknown_field_skip():
    original = Frame(
        seq_id=42,
        log_id=987654321,
        service=33554433,
        method=FRAME_TYPE_DATA,
        headers=[
            Header(key="type", value="event"),
            Header(key="message_id", value="mid_001"),
            Header(key="sum", value="1"),
            Header(key="seq", value="0"),
        ],
        payload_encoding="json",
        payload_type="event",
        payload=b'{"header":{"event_type":"im.message.receive_v1"}}',
        log_id_new="log_new_abc123",
    )
    encoded = encode_frame(original)
    # Append an unknown varint field (#15, wire 0) to verify forward compatibility.
    encoded_with_extra = encoded + bytes([(15 << 3) | 0, 123])
    decoded = decode_frame(encoded_with_extra)

    assert decoded.seq_id == 42
    assert decoded.log_id == 987654321
    assert decoded.service == 33554433
    assert decoded.method == FRAME_TYPE_DATA
    assert decoded.header_value("type") == "event"
    assert decoded.header_value("message_id") == "mid_001"
    assert decoded.payload_encoding == "json"
    assert decoded.payload_type == "event"
    assert decoded.payload == original.payload
    assert decoded.log_id_new == "log_new_abc123"


def test_fragment_assembler_combines_multiframe_payload():
    asm = FragmentAssembler()
    assert asm.add("m1", 3, 2, b"world") is None
    assert asm.add("m1", 3, 0, b"hello") is None
    combined = asm.add("m1", 3, 1, b"_")
    assert combined == b"hello_world"


def test_infer_receive_id_type_and_humanize_reason():
    assert infer_receive_id_type("oc_12345") == "chat_id"
    assert infer_receive_id_type("ou_12345") == "open_id"
    assert infer_receive_id_type("on_12345") == "union_id"
    assert infer_receive_id_type("a@example.com") == "email"
    assert "HTTP 500" in _humanize_playback_reason("playback_http_500: All Quark sources invalid")
    assert "超时" in _humanize_playback_reason("TimeoutError")


@pytest.mark.asyncio
async def test_feishu_app_config_test_and_repair_notifications(session):
    _TOKEN_CACHE.clear()
    sent_requests: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sent_requests.append((str(request.url), body))
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-test-token", "expire": 7200})
        if request.url.path.endswith("/open-apis/im/v1/messages"):
            assert request.headers.get("Authorization") == "Bearer t-test-token"
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_test_001"}})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)

    # Save feishu_app without receive_id (allowed so long-connection can boot and accept "绑定")
    await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu_app",
        feishu_app_id="cli_test12345",
        feishu_app_secret="sec_test_secret_999",
    )
    await session.commit()

    # Test before binding confirms credentials and guides user to send "绑定"
    pre_bind_test = await send_test_notification(session, transport=transport)
    assert pre_bind_test["ok"] is True
    assert "绑定" in pre_bind_test["message"]

    # Bind receive target via helper (as triggered by "绑定" command)
    await bind_feishu_receive_target(session, "ou_user_abc", operator_open_id="ou_user_abc")
    await session.commit()
    cfg = await notification_config(session)
    assert cfg["feishu_receive_id"] == "ou_user_abc"
    assert cfg["feishu_allowed_open_ids"] == "ou_user_abc"

    # Seed a movie/episode + enqueue playback repair with explicit HTTP 500 reason
    item = MediaItem(id="mi_hp_1", media_type=MediaType.tv, title="哈利·波特", year=2026, tmdb_id="99999")
    ep = MediaEpisode(id="ep_hp_1", media_item_id="mi_hp_1", season_number=1, episode_number=1)
    mf = MediaFile(
        id="mf_hp_1",
        media_item_id="mi_hp_1",
        episode_id="ep_hp_1",
        filename="Harry.Potter.2026.S01E01.2160p.mkv",
        status=ItemStatus.active,
    )
    session.add_all([item, ep, mf])
    await session.commit()

    await enqueue_playback_repair("mf_hp_1", "playback_http_500: All Quark sources invalid")
    delivered = await deliver_notifications(session, transport=transport)
    await session.commit()
    assert delivered["sent"] == 1

    # Verify the pushed Feishu Card 2.0 includes movie title, episode, concrete reason, and action buttons
    msg_reqs = [b for u, b in sent_requests if "/im/v1/messages" in u]
    assert len(msg_reqs) == 1
    card = json.loads(msg_reqs[0]["content"])
    assert card["schema"] == "2.0"
    assert "哈利·波特" in card["header"]["title"]["content"]
    assert "S01E01" in card["header"]["title"]["content"]
    md_text = _card_markdown_text(card)
    assert "HTTP 500" in md_text
    assert "当前绑定的所有夸克分享源均已失效" in md_text
    btns = _card_buttons(card)
    assert btns and any(_button_action_value(btn).get("action") == "retry_repair" for btn in btns)
    assert any(_button_action_value(btn).get("action") == "incident_action" for btn in btns)

    # Verify repair outcome notification sends a green success card
    ok = await send_repair_outcome_notification(
        session,
        title="自动修复成功：《哈利·波特》(2026) S01E01",
        message="**修复结果**：✅ 已自动替换新源并实测可播",
        severity="success",
        transport=transport,
    )
    assert ok is True
    msg_reqs = [b for u, b in sent_requests if "/im/v1/messages" in u]
    assert len(msg_reqs) == 2
    ok_card = json.loads(msg_reqs[-1]["content"])
    assert ok_card["header"]["template"] == "green"
    assert "自动修复成功" in ok_card["header"]["title"]["content"]


@pytest.mark.asyncio
async def test_feishu_bot_bind_status_and_card_retry_callback(session):
    _TOKEN_CACHE.clear()
    sent_cards: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-bot-token", "expire": 7200})
        if "/open-apis/im/v1/messages" in request.url.path:
            sent_cards.append(json.loads(body["content"]))
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_reply_1"}})
        return httpx.Response(404)

    await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu_app",
        feishu_app_id="cli_bot_test",
        feishu_app_secret="sec_bot_test_123",
    )
    item = MediaItem(id="mi_bot_1", media_type=MediaType.movie, title="沙丘", year=2021, tmdb_id="438631")
    mf = MediaFile(id="mf_bot_1", media_item_id="mi_bot_1", filename="Dune.2021.2160p.mkv", status=ItemStatus.active)
    job = PlaybackRepairJob(
        media_file_id="mf_bot_1",
        status="stopped",
        phase="current",
        attempts=5,
        error="TimeoutError",
        next_retry_at=datetime.now(timezone.utc),
    )
    session.add_all([item, mf, job])
    await session.commit()

    dispatcher = FeishuBotDispatcher(transport=httpx.MockTransport(handler))

    # 1a. Fail-closed: bare "绑定" without one-time code must be rejected even when unbound
    await dispatcher.handle_ws_event(
        "event",
        {
            "header": {"event_id": "ev_bind_reject", "event_type": "im.message.receive_v1"},
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_stranger_first"}},
                "message": {
                    "message_id": "om_in_0",
                    "chat_id": "oc_p2p_0",
                    "chat_type": "p2p",
                    "message_type": "text",
                    "content": json.dumps({"text": "绑定"}),
                },
            },
        },
    )
    await asyncio.gather(*list(dispatcher._background_tasks))
    cfg_before = await notification_config(session)
    assert not cfg_before.get("feishu_receive_id")
    assert any("绑定口令" in c["header"]["title"]["content"] or "绑定口令" in _card_markdown_text(c) for c in sent_cards)

    # 1b. Issue one-time bind code from admin backend, then send "绑定 <code>"
    sent_cards.clear()
    issued = await issue_feishu_bind_code(session)
    await session.commit()
    bind_code = issued["code"]
    await dispatcher.handle_ws_event(
        "event",
        {
            "header": {"event_id": "ev_bind_1", "event_type": "im.message.receive_v1"},
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_owner_1"}},
                "message": {
                    "message_id": "om_in_1",
                    "chat_id": "oc_p2p_1",
                    "chat_type": "p2p",
                    "message_type": "text",
                    "content": json.dumps({"text": f"绑定 {bind_code}"}),
                },
            },
        },
    )
    await asyncio.gather(*list(dispatcher._background_tasks))
    cfg = await notification_config(session)
    assert cfg["feishu_receive_id"] == "ou_owner_1"
    assert cfg["feishu_allowed_open_ids"] == "ou_owner_1"
    assert any("绑定成功" in c["header"]["title"]["content"] for c in sent_cards)

    # 2. Unauthorized user gets rejected
    sent_cards.clear()
    await dispatcher.handle_ws_event(
        "event",
        {
            "header": {"event_id": "ev_unauth_1", "event_type": "im.message.receive_v1"},
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_stranger"}},
                "message": {
                    "message_id": "om_in_2",
                    "chat_id": "oc_p2p_2",
                    "chat_type": "p2p",
                    "message_type": "text",
                    "content": json.dumps({"text": "状态"}),
                },
            },
        },
    )
    await asyncio.gather(*list(dispatcher._background_tasks))
    assert any("无权操作" in c["header"]["title"]["content"] for c in sent_cards)

    # 3. Authorized user clicks "retry_repair" button on card
    sent_cards.clear()
    cb_resp = await dispatcher.handle_ws_event(
        "event",
        {
            "header": {"event_id": "ev_cb_1", "event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": "ou_owner_1"},
                "context": {"open_chat_id": "oc_p2p_1", "open_message_id": "om_card_1"},
                "action": {"value": {"action": "retry_repair", "media_file_id": "mf_bot_1", "title": "沙丘"}},
            },
        },
    )
    assert cb_resp is not None and cb_resp["toast"]["type"] == "success"
    await asyncio.gather(*list(dispatcher._background_tasks))

    session.expire_all()
    refreshed_job = await session.scalar(select(PlaybackRepairJob).where(PlaybackRepairJob.media_file_id == "mf_bot_1"))
    assert refreshed_job is not None
    assert refreshed_job.status == "queued"
    assert refreshed_job.attempts == 0
    assert any("已重新触发修复" in c["header"]["title"]["content"] for c in sent_cards)


@pytest.mark.asyncio
async def test_repeated_playback_failure_notifies_even_while_repair_in_retry(session):
    _TOKEN_CACHE.clear()
    sent_cards: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-repeat", "expire": 7200})
        if "/open-apis/im/v1/messages" in request.url.path:
            sent_cards.append(json.loads(body["content"]))
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_repeat_1"}})
        return httpx.Response(404)

    item = MediaItem(id="mi_rep_1", media_type=MediaType.tv, title="哈利·波特", year=2026, tmdb_id="224377")
    ep = MediaEpisode(id="ep_rep_1", media_item_id="mi_rep_1", season_number=1, episode_number=1)
    mf = MediaFile(
        id="mf_rep_1",
        media_item_id="mi_rep_1",
        episode_id="ep_rep_1",
        filename="Harry.Potter.2026.S01E01.mkv",
        status=ItemStatus.active,
    )
    job = PlaybackRepairJob(
        media_file_id="mf_rep_1",
        status="retry",
        phase="current",
        attempts=4,
        error="尚未找到身份正确的可用资源，将自动重试",
        next_retry_at=datetime.now(timezone.utc),
    )
    old_inc = Incident(
        kind="playback_repair",
        severity="warning",
        dedup_key="playback_repair:mf_rep_1",
        fingerprint="old-fp",
        title="播放自动修复等待重试",
        message="尚未找到身份正确的可用资源",
        status="open",
        notification_status="disabled",
    )
    session.add_all([item, ep, mf, job, old_inc])
    await session.commit()

    # Now enable Feishu notifications and simulate user playing again -> HTTP 502.
    await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu_app",
        feishu_app_id="cli_rep_test",
        feishu_app_secret="sec_rep_test_123",
        feishu_receive_id="ou_rep_user",
    )
    await session.commit()

    await enqueue_playback_repair("mf_rep_1", "playback_http_502: 上游视频源暂时不可用")
    session.expire_all()
    delivery = await deliver_notifications(session, transport=httpx.MockTransport(handler))
    await session.commit()
    assert delivery["sent"] == 1
    assert len(sent_cards) == 1
    assert "哈利·波特" in sent_cards[0]["header"]["title"]["content"]
    assert "502" in _card_markdown_text(sent_cards[0])
    assert "4/" in _card_markdown_text(sent_cards[0])

    # Immediate duplicate playback retry within 60s should be throttled (no spam).
    await enqueue_playback_repair("mf_rep_1", "playback_http_502: 上游视频源暂时不可用")
    session.expire_all()
    delivery2 = await deliver_notifications(session, transport=httpx.MockTransport(handler))
    await session.commit()
    assert delivery2["sent"] == 0
    assert len(sent_cards) == 1


@pytest.mark.asyncio
async def test_notification_type_switches_and_emby_playback_start_monitor(session):
    from internal.config.settings import get_settings
    from internal.emby.playback_monitor import PlaybackSessionMonitor, _LOCAL_DEDUP
    from internal.incidents import is_notification_kind_enabled, record_incident

    _TOKEN_CACHE.clear()
    _LOCAL_DEDUP.clear()
    sent_cards: list[dict] = []

    def feishu_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-switch", "expire": 7200})
        if "/open-apis/im/v1/messages" in request.url.path:
            sent_cards.append(json.loads(body["content"]))
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_sw_1"}})
        return httpx.Response(404)

    cfg = await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu_app",
        feishu_app_id="cli_sw_test",
        feishu_app_secret="sec_sw_test_123",
        feishu_receive_id="ou_sw_user",
        notify_on_playback_error=False,
        notify_on_repair_result=False,
        notify_on_playback_start=True,
        playback_start_series_mode="every_episode",
        notify_on_system_error=True,
        notify_on_ingest=False,
    )
    await session.commit()

    assert is_notification_kind_enabled(cfg, "playback_repair") is False
    assert is_notification_kind_enabled(cfg, "playback_repair_result") is False
    assert is_notification_kind_enabled(cfg, "playback_start") is True
    assert is_notification_kind_enabled(cfg, "quark_auth") is True
    assert is_notification_kind_enabled(cfg, "ingest_summary") is False

    # Disabled playback_repair incident should not deliver; enabled system error should deliver.
    inc_pb = await record_incident(
        session,
        kind="playback_repair",
        dedup_key="playback_repair:muted_1",
        title="Muted playback error",
        message="should not push",
        fingerprint="fp-muted",
    )
    inc_sys = await record_incident(
        session,
        kind="quark_auth",
        dedup_key="quark:auth_test",
        title="夸克凭据过期",
        message="需要重新登录",
        fingerprint="fp-sys",
    )
    await session.commit()
    assert inc_pb.notification_status == "disabled"
    assert inc_sys.notification_status == "pending"

    res = await deliver_notifications(session, transport=httpx.MockTransport(feishu_handler))
    await session.commit()
    assert res["sent"] == 1
    assert len(sent_cards) == 1
    assert "夸克凭据过期" in sent_cards[0]["header"]["title"]["content"]

    # Repair outcome should be suppressed while notify_on_repair_result=False.
    ok_suppressed = await send_repair_outcome_notification(
        session,
        title="自动修复成功",
        message="test",
        transport=httpx.MockTransport(feishu_handler),
    )
    assert ok_suppressed is False

    # Emby PlaybackSessionMonitor: seed baseline, then push on new playback and next episode.
    sent_cards.clear()

    class _FakeEmby:
        enabled = True

        def __init__(self) -> None:
            self.sessions: list[dict] = []

        async def list_sessions(self) -> list[dict]:
            return list(self.sessions)

    fake_emby = _FakeEmby()
    monitor = PlaybackSessionMonitor(repeat_cooldown_seconds=600)
    settings = get_settings()

    # 1st poll seeds already-playing session silently.
    fake_emby.sessions = [
        {
            "Id": "sess_old",
            "UserName": "admin",
            "Client": "SenPlayer",
            "DeviceName": "iPhone",
            "NowPlayingItem": {"Id": "item_old", "Type": "Movie", "Name": "旧电影", "ProductionYear": 2020},
        }
    ]
    assert await monitor.poll_once(
        session, settings, emby_client=fake_emby, notify_transport=httpx.MockTransport(feishu_handler), now_mono=100.0
    ) == 0
    assert sent_cards == []

    # 2nd poll: Apple TV starts watching 虫师 S01E01 -> sends 1 card.
    fake_emby.sessions.append(
        {
            "Id": "sess_atv",
            "UserName": "admin",
            "Client": "SenPlayer",
            "DeviceName": "Apple TV",
            "NowPlayingItem": {
                "Id": "item_ep1",
                "Type": "Episode",
                "SeriesName": "虫师",
                "Name": "绿之座",
                "ProductionYear": 2005,
                "ParentIndexNumber": 1,
                "IndexNumber": 1,
                "MediaStreams": [
                    {"Type": "Video", "Width": 3840, "Height": 2160, "Codec": "hevc", "VideoRangeType": "DOVI"}
                ],
            },
        }
    )
    assert await monitor.poll_once(
        session, settings, emby_client=fake_emby, notify_transport=httpx.MockTransport(feishu_handler), now_mono=105.0
    ) == 1
    assert len(sent_cards) == 1
    assert sent_cards[0]["header"]["template"] == "indigo"
    assert "🎬 开始播放：《虫师》 (2005) S01E01 · 绿之座" in sent_cards[0]["header"]["title"]["content"]
    md = _card_markdown_text(sent_cards[0])
    assert "admin" in md
    assert "Apple TV · SenPlayer" in md
    assert "4K · Dolby Vision · HEVC" in md

    # 3rd poll: still playing same episode -> no duplicate.
    assert await monitor.poll_once(
        session, settings, emby_client=fake_emby, notify_transport=httpx.MockTransport(feishu_handler), now_mono=110.0
    ) == 0

    # 4th poll: switches to S01E02 -> sends 1 new card.
    fake_emby.sessions[1]["NowPlayingItem"] = {
        "Id": "item_ep2",
        "Type": "Episode",
        "SeriesName": "虫师",
        "Name": "第2集",
        "ProductionYear": 2005,
        "ParentIndexNumber": 1,
        "IndexNumber": 2,
    }
    assert await monitor.poll_once(
        session, settings, emby_client=fake_emby, notify_transport=httpx.MockTransport(feishu_handler), now_mono=115.0
    ) == 1
    assert len(sent_cards) == 2
    assert "S01E02" in sent_cards[1]["header"]["title"]["content"]


def test_humanize_error_message_translates_english_db_and_http_errors():
    from internal.common.error_messages import (
        humanize_error_message,
        translate_notification_text,
        translate_status_label,
    )

    dup_err = (
        '(sqlalchemy.dialects.postgresql.asyncpg.IntegrityError) '
        'duplicate key value violates unique constraint "uq_directed_search_candidate" '
        'DETAIL: Key (job_id, share_url, share_file_id)=(89f1c, https://pan.quark.cn/s/2405c, fid1) already exists. '
        '[SQL: INSERT INTO directed_search_results ...]'
    )
    zh_dup = humanize_error_message(dup_err)
    assert "重复候选记录" in zh_dup
    assert "sqlalchemy" not in zh_dup.lower()
    assert "[SQL:" not in zh_dup

    not_null_err = (
        "(sqlalchemy.dialects.postgresql.asyncpg.IntegrityError) "
        "<class 'asyncpg.exceptions.NotNullViolationError'>: "
        'null value in column "media_file_id" of relation "media_sources" violates not-null constraint'
    )
    zh_nn = humanize_error_message(not_null_err)
    assert "字段缺失" in zh_nn
    assert "NotNullViolationError" not in zh_nn

    http404 = (
        "Client error '404 ' for url 'https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token?pr=ucpro&fr=pc'\n"
        "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/404"
    )
    zh_404 = humanize_error_message(http404)
    assert "夸克分享链接已失效" in zh_404
    assert "mozilla.org" not in zh_404

    mixed = "**作品**：《哈利·波特》\n**具体原因**：TMDB metadata unavailable\n**详情**：Client error '403 ' for url 'https://pan.quark.cn/s/abc'"
    zh_mixed = translate_notification_text(mixed)
    assert "TMDB 影视元数据暂时无法获取" in zh_mixed
    assert "HTTP 403" in zh_mixed
    assert "Client error" not in zh_mixed

    assert translate_status_label("deferred") == "等待重试"
    assert translate_status_label("retry") == "等待重试"


@pytest.mark.asyncio
async def test_stream_fast_notify_and_activity_log_dedup_for_senplayer(session):
    from internal.config.settings import get_settings
    from internal.emby.playback_monitor import (
        PlaybackSessionMonitor,
        _LOCAL_DEDUP,
        notify_playback_started_from_stream,
    )

    _TOKEN_CACHE.clear()
    _LOCAL_DEDUP.clear()
    sent_cards: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-sen", "expire": 7200})
        if "/open-apis/im/v1/messages" in request.url.path:
            sent_cards.append(json.loads(body["content"]))
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_sen_1"}})
        return httpx.Response(404)

    await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu_app",
        feishu_app_id="cli_sen_test",
        feishu_app_secret="sec_sen_test_123",
        feishu_receive_id="ou_sen_user",
        notify_on_playback_start=True,
        playback_start_series_mode="every_episode",
    )
    item = MediaItem(id="mi_lz_1", media_type=MediaType.tv, title="新聊斋", year=2026, tmdb_id="55555")
    ep = MediaEpisode(id="ep_lz_28", media_item_id="mi_lz_1", season_number=1, episode_number=28)
    mf = MediaFile(
        id="mf_lz_28",
        media_item_id="mi_lz_1",
        episode_id="ep_lz_28",
        filename="新聊斋.S01E28.1080p.mkv",
        resolution="1080p",
        codec="HEVC",
        status=ItemStatus.active,
    )
    session.add_all([item, ep, mf])
    await session.commit()

    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    class _FakeSenPlayerEmby:
        enabled = True

        def __init__(self) -> None:
            self.sessions = [
                {
                    "Id": "sess_iphone",
                    "UserName": "admin",
                    "Client": "SenPlayer",
                    "DeviceName": "iPhone",
                    "LastActivityDate": now_iso,
                    "NowPlayingItem": None,  # iPhone SenPlayer doesn't report live NowPlayingItem!
                }
            ]
            self.activities = [
                {
                    "Id": 929,
                    "Type": "playback.stop",
                    "Name": "Apple TV 上 admin 已停止播放 旧剧 - S1, Ep1",
                    "ItemId": "100",
                }
            ]

        async def list_sessions(self) -> list[dict]:
            return list(self.sessions)

        async def list_activity_log(self, *, limit: int = 20) -> list[dict]:
            return list(self.activities)

    fake_emby = _FakeSenPlayerEmby()
    monitor = PlaybackSessionMonitor(repeat_cooldown_seconds=600)
    settings = get_settings()

    # Seed monitor baseline (Id=929)
    assert await monitor.poll_once(
        session, settings, emby_client=fake_emby, notify_transport=httpx.MockTransport(handler), now_mono=200.0
    ) == 0

    # 1. Stream fast-path fires immediately when /api/v1/play succeeds (even with Lavf UA because recent Emby user exists).
    pushed = await notify_playback_started_from_stream(
        "mf_lz_28",
        user_agent="Lavf/60.16.100",
        client_ip="172.30.253.1",
        settle_delay=0,
        emby_client=fake_emby,
        notify_transport=httpx.MockTransport(handler),
        now_mono=201.0,
    )
    assert pushed is True
    assert len(sent_cards) == 1
    assert "新聊斋" in sent_cards[0]["header"]["title"]["content"]
    assert "S01E28" in sent_cards[0]["header"]["title"]["content"]
    md = _card_markdown_text(sent_cards[0])
    assert "admin" in md
    assert "iPhone · SenPlayer" in md
    assert "1080p · HEVC" in md

    # 2. 8s later, iPhone SenPlayer exits and fires 73ms playback.start + playback.stop in ActivityLog -> deduplicated!
    fake_emby.activities.insert(
        0,
        {
            "Id": 930,
            "Type": "playback.start",
            "Name": "admin 在 iPhone 上开始播放 新聊斋 - S1, Ep28 - 龙飞相公(一)",
            "ItemId": "666982",
        },
    )
    assert await monitor.poll_once(
        session, settings, emby_client=fake_emby, notify_transport=httpx.MockTransport(handler), now_mono=209.0
    ) == 0
    assert len(sent_cards) == 1

    # 3. Another episode only seen in ActivityLog (73ms brief play) IS caught and pushed!
    fake_emby.activities.insert(
        0,
        {
            "Id": 932,
            "Type": "playback.start",
            "Name": "admin 在 iPhone 上开始播放 新聊斋 - S1, Ep29 - 龙飞相公(二)",
            "ItemId": "666983",
        },
    )
    assert await monitor.poll_once(
        session, settings, emby_client=fake_emby, notify_transport=httpx.MockTransport(handler), now_mono=215.0
    ) == 1
    assert len(sent_cards) == 2
    assert "S01E29" in sent_cards[1]["header"]["title"]["content"]
    assert "iPhone · SenPlayer" in _card_markdown_text(sent_cards[1])


@pytest.mark.asyncio
async def test_partial_apply_validation_and_feishu_confirm_prompt(session):
    from datetime import timedelta
    from internal.db.models import (
        DirectedSearchJob,
        DirectedSearchJobStatus,
        DirectedSearchResult,
        DirectedSearchResultStatus,
    )
    from internal.discovery.directed_application import _validate_coverage

    _TOKEN_CACHE.clear()
    sent_cards: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-partial", "expire": 7200})
        if "/open-apis/im/v1/messages" in request.url.path:
            sent_cards.append(json.loads(body["content"]))
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_p_1"}})
        return httpx.Response(404)

    await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu_app",
        feishu_app_id="cli_part_test",
        feishu_app_secret="sec_part_test_123",
        feishu_receive_id="ou_part_owner",
        feishu_allowed_open_ids="ou_part_owner",
    )
    job = DirectedSearchJob(
        id="job_wdqk_1",
        title="武动乾坤",
        media_type=MediaType.anime,
        year=2019,
        tmdb_id="87007",
        mode="new",
        scope="item",
        status=DirectedSearchJobStatus.partial,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
    )
    res = DirectedSearchResult(
        id="res_wdqk_1",
        job_id="job_wdqk_1",
        share_url="https://pan.quark.cn/s/4a51c550c777",
        share_id="4a51c550c777",
        share_file_id="fid_1",
        candidate_title="武动乾坤 第七季(2026) 更07集，附前6季",
        filename="07.mkv",
        file_size=1_400_000_000,
        episode_map=json.dumps({"1x1": {"fid": "f1", "filename": "01.mkv"}}),
        coverage_status="partial",
        coverage_detail=json.dumps(
            {
                "expected_total": 79,
                "found_total": 78,
                "missing_total": 1,
                "coverage_percent": 98.7,
                "missing_ranges": ["S02E08"],
            },
            ensure_ascii=False,
        ),
        status=DirectedSearchResultStatus.unconfirmed,
    )
    session.add_all([job, res])
    await session.commit()

    # Strict mode rejects partial candidate; allow_partial=True accepts it.
    with pytest.raises(ValueError, match="完整性验证"):
        _validate_coverage(job, [res], allow_partial=False)
    _validate_coverage(job, [res], allow_partial=True)

    # Feishu callback "confirm_partial_apply" sends a second-step confirmation card with S02E08 detail.
    dispatcher = FeishuBotDispatcher(transport=httpx.MockTransport(handler))
    cb = await dispatcher.handle_ws_event(
        "event",
        {
            "header": {"event_id": "ev_part_confirm", "event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": "ou_part_owner"},
                "context": {"open_chat_id": "oc_p2p_1", "open_message_id": "om_card_p1"},
                "action": {"value": {"action": "confirm_partial_apply", "job_id": "job_wdqk_1", "result_id": "res_wdqk_1"}},
            },
        },
    )
    assert cb is not None and cb["toast"]["type"] == "info"
    await asyncio.gather(*list(dispatcher._background_tasks))
    assert any("确认缺集先入库" in c["header"]["title"]["content"] for c in sent_cards)
    card_md = _card_markdown_text(sent_cards[0])
    assert "78/79" in card_md
    assert "S02E08" in card_md


@pytest.mark.asyncio
async def test_partial_publish_registers_catalog_target_for_backfill(session):
    from internal.db.models import CatalogTarget, CatalogTargetStatus, MediaItem
    from internal.discovery.directed_application import _refresh_publishable_state

    item = MediaItem(
        id="item_wdqk_partial",
        media_type=MediaType.anime,
        title="武动乾坤",
        year=2019,
        tmdb_id="87007",
        extra_meta=json.dumps({"expected_episode_count": 79}),
    )
    session.add(item)
    await session.flush()
    await _refresh_publishable_state(session, item, allow_partial=True)
    await session.commit()

    meta = json.loads(item.extra_meta)
    assert meta["allow_partial_publish"] is True
    target = await session.scalar(select(CatalogTarget).where(CatalogTarget.tmdb_id == "87007"))
    assert target is not None
    assert target.status == CatalogTargetStatus.pending
    assert target.matched_media_item_id == "item_wdqk_partial"
    assert target.source == "directed_partial"


def _tiny_jpeg_bytes() -> bytes:
    import io
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (40, 60), (42, 128, 220)).save(buf, format="JPEG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_feishu_image_upload_cache_and_permission_fallback(session):
    from internal.feishu.client import FeishuAppClient
    from internal.feishu.media import resolve_and_upload_poster_key

    _TOKEN_CACHE.clear()
    clear_feishu_media_caches()

    # 1. Image upload + in-memory cache hit avoids duplicate uploads
    upload_calls = 0
    jpeg_bytes = _tiny_jpeg_bytes()

    def ok_handler(request: httpx.Request) -> httpx.Response:
        nonlocal upload_calls
        if request.url.host == "image.tmdb.org":
            return httpx.Response(200, content=jpeg_bytes, headers={"content-type": "image/jpeg"})
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-img-ok", "expire": 7200})
        if request.url.path.endswith("/open-apis/im/v1/images"):
            upload_calls += 1
            assert b'name="image_type"' in request.content
            assert b"message" in request.content
            return httpx.Response(200, json={"code": 0, "data": {"image_key": "img_v3_cached_001"}})
        return httpx.Response(404)

    transport = httpx.MockTransport(ok_handler)
    client = FeishuAppClient("cli_img_ok", "sec_img_ok", transport=transport)

    k1 = await resolve_and_upload_poster_key(
        client,
        poster_path="/demo_poster_01.jpg",
        image_transport=transport,
    )
    k2 = await resolve_and_upload_poster_key(
        client,
        poster_path="/demo_poster_01.jpg",
        image_transport=transport,
    )
    assert k1 == "img_v3_cached_001"
    assert k2 == "img_v3_cached_001"
    assert upload_calls == 1

    # 3. Missing im:resource permission triggers circuit breaker & degrades to text-only card
    deny_uploads = 0
    sent_cards: list[dict] = []

    def deny_handler(request: httpx.Request) -> httpx.Response:
        nonlocal deny_uploads
        if request.url.host == "image.tmdb.org":
            return httpx.Response(200, content=jpeg_bytes, headers={"content-type": "image/jpeg"})
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-img-deny", "expire": 7200})
        if request.url.path.endswith("/open-apis/im/v1/images"):
            deny_uploads += 1
            return httpx.Response(400, json={"code": 99991672, "msg": "Access denied: missing im:resource"})
        if request.url.path.endswith("/open-apis/im/v1/messages"):
            body = json.loads(request.content.decode("utf-8"))
            sent_cards.append(json.loads(body["content"]))
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_degraded_1"}})
        return httpx.Response(404)

    await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu_app",
        feishu_app_id="cli_img_deny",
        feishu_app_secret="sec_img_deny",
        feishu_receive_id="ou_img_deny",
        notify_on_ingest=True,
    )
    await session.commit()

    deny_transport = httpx.MockTransport(deny_handler)
    ok1 = await send_ingest_summary_notification(
        session,
        titles=["流浪地球2"],
        total_new=1,
        poster_path="/deny_poster_1.jpg",
        transport=deny_transport,
    )
    ok2 = await send_ingest_summary_notification(
        session,
        titles=["流浪地球3"],
        total_new=1,
        poster_path="/deny_poster_2.jpg",
        transport=deny_transport,
    )
    assert ok1 is True and ok2 is True
    assert deny_uploads == 1  # Second notification skipped upload because circuit breaker tripped
    assert len(sent_cards) == 2
    assert _card_images(sent_cards[0]) == []
    assert "流浪地球2" in _card_markdown_text(sent_cards[0])


@pytest.mark.asyncio
async def test_poster_artwork_in_playback_start_and_ingest_notifications(session):
    from internal.emby.playback_monitor import _LOCAL_DEDUP, notify_playback_started_from_stream

    _TOKEN_CACHE.clear()
    _LOCAL_DEDUP.clear()
    clear_feishu_media_caches()

    jpeg_bytes = _tiny_jpeg_bytes()
    sent_cards: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "image.tmdb.org":
            return httpx.Response(200, content=jpeg_bytes, headers={"content-type": "image/jpeg"})
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-poster-card", "expire": 7200})
        if request.url.path.endswith("/open-apis/im/v1/images"):
            return httpx.Response(200, json={"code": 0, "data": {"image_key": "img_v3_poster_99"}})
        if request.url.path.endswith("/open-apis/im/v1/messages"):
            body = json.loads(request.content.decode("utf-8"))
            sent_cards.append(json.loads(body["content"]))
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_poster_1"}})
        return httpx.Response(404)

    await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu_app",
        feishu_app_id="cli_poster_live",
        feishu_app_secret="sec_poster_live",
        feishu_receive_id="ou_poster_user",
        notify_on_playback_start=True,
        notify_on_ingest=True,
    )
    item = MediaItem(
        id="mi_poster_1",
        media_type=MediaType.movie,
        title="沙丘2",
        year=2024,
        tmdb_id="693134",
        poster_path="/dune2_poster.jpg",
    )
    mf = MediaFile(
        id="mf_poster_1",
        media_item_id="mi_poster_1",
        filename="Dune.Part.Two.2024.2160p.mkv",
        resolution="4K",
        hdr_type="Dolby Vision",
        codec="HEVC",
        status=ItemStatus.active,
    )
    session.add_all([item, mf])
    await session.commit()

    class _NoEmby:
        enabled = False

    transport = httpx.MockTransport(handler)
    pushed = await notify_playback_started_from_stream(
        "mf_poster_1",
        user_agent="Infuse/7.7",
        client_ip="192.168.1.5",
        settle_delay=0,
        emby_client=_NoEmby(),  # type: ignore[arg-type]
        notify_transport=transport,
        now_mono=500.0,
    )
    assert pushed is True
    assert len(sent_cards) == 1
    assert sent_cards[0]["schema"] == "2.0"
    imgs = _card_images(sent_cards[0])
    assert len(imgs) == 1 and imgs[0]["img_key"] == "img_v3_poster_99"
    assert "沙丘2" in sent_cards[0]["header"]["title"]["content"]

    ingested = await send_ingest_summary_notification(
        session,
        titles=["沙丘2"],
        total_new=1,
        poster_item_id="mi_poster_1",
        transport=transport,
    )
    assert ingested is True
    assert len(sent_cards) == 2
    assert _card_images(sent_cards[1])[0]["img_key"] == "img_v3_poster_99"


@pytest.mark.asyncio
async def test_feishu_bottom_menu_v6_routing_and_auth(session):
    _TOKEN_CACHE.clear()
    clear_feishu_media_caches()
    sent_cards: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-menu", "expire": 7200})
        if "/open-apis/im/v1/messages" in request.url.path:
            body = json.loads(request.content.decode("utf-8"))
            sent_cards.append(json.loads(body["content"]))
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_menu_1"}})
        return httpx.Response(404)

    await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu_app",
        feishu_app_id="cli_menu_test",
        feishu_app_secret="sec_menu_test",
        feishu_receive_id="ou_menu_owner",
        feishu_allowed_open_ids="ou_menu_owner",
    )
    await session.commit()

    dispatcher = FeishuBotDispatcher(transport=httpx.MockTransport(handler))

    # Unauthorized bottom menu click is rejected
    await dispatcher.handle_ws_event(
        "event",
        {
            "header": {"event_id": "ev_menu_unauth", "event_type": "application.bot.menu_v6"},
            "event": {
                "event_key": "menu_home",
                "operator": {"operator_id": {"open_id": "ou_stranger_menu"}},
            },
        },
    )
    await asyncio.gather(*list(dispatcher._background_tasks))
    assert any("无权操作" in c["header"]["title"]["content"] for c in sent_cards)

    # Authorized menu_home sends Home Dashboard (concise KPI + nav buttons + quick tips, no inline search form)
    sent_cards.clear()
    await dispatcher.handle_ws_event(
        "event",
        {
            "header": {"event_id": "ev_menu_home", "event_type": "application.bot.menu_v6"},
            "event": {
                "event_key": "menu_home",
                "operator": {"operator_id": {"open_id": "ou_menu_owner"}},
            },
        },
    )
    await asyncio.gather(*list(dispatcher._background_tasks))
    assert len(sent_cards) == 1
    home_card = sent_cards[0]
    assert home_card["schema"] == "2.0"
    assert "控制台" in home_card["header"]["title"]["content"]
    assert home_card["header"]["subtitle"]["content"] == "私人云端影库 · 汇云端好片，织私人影院"
    home_md = _card_markdown_text(home_card)
    assert "夸克" not in home_md
    assert "ou_menu_owner" not in home_md
    assert "直接发片名搜片" in home_md
    tags = [el["tag"] for el in _walk_card_elements(home_card)]
    assert "form" not in tags and "input" not in tags
    kpi_sets = [
        el
        for el in home_card["body"]["elements"]
        if el.get("tag") == "column_set" and el.get("background_style") == "grey"
    ]
    assert len(kpi_sets) == 1 and len(kpi_sets[0]["columns"]) == 4
    # Ensure no quark_qr_start button, "后台任务" moved under "设置", refresh button uses boxed default style, and nav rows are <= 2 cols
    home_btns = _card_buttons(home_card)
    assert all(_button_action_value(b).get("action") != "quark_qr_start" for b in home_btns)
    settings_btn = next((b for b in home_btns if "设置" in b["text"]["content"]), None)
    assert settings_btn is not None and _button_action_value(settings_btn).get("panel") == "settings"
    assert all("后台任务" not in b["text"]["content"] for b in home_btns)
    refresh_btn = next((b for b in home_btns if "刷新面板" in b["text"]["content"]), None)
    assert refresh_btn is not None and refresh_btn["type"] == "default"
    nav_rows = [
        el
        for el in home_card["body"]["elements"]
        if el.get("tag") == "column_set" and el.get("background_style") == "default"
    ]
    assert all(len(row["columns"]) <= 2 for row in nav_rows)

    # Authorized menu_tasks sends Tasks Panel
    sent_cards.clear()
    await dispatcher.handle_ws_event(
        "event",
        {
            "header": {"event_id": "ev_menu_tasks", "event_type": "application.bot.menu_v6"},
            "event": {
                "event_key": "menu_tasks",
                "operator": {"operator_id": {"open_id": "ou_menu_owner"}},
            },
        },
    )
    await asyncio.gather(*list(dispatcher._background_tasks))
    assert len(sent_cards) == 1
    assert "后台定时任务" in sent_cards[0]["header"]["title"]["content"]


@pytest.mark.asyncio
async def test_single_card_in_place_navigation_incidents_repairs_watchlist_and_tasks(session):
    from internal.db.models import CatalogTarget, CatalogTargetStatus, TaskState, WatchlistEntry

    _TOKEN_CACHE.clear()
    clear_feishu_media_caches()

    sent_texts_nav: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-nav", "expire": 7200})
        if "/open-apis/im/v1/messages" in request.url.path:
            body = json.loads(request.content.decode("utf-8"))
            if body.get("msg_type") == "text":
                sent_texts_nav.append(json.loads(body["content"]).get("text", ""))
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_nav_1"}})
        return httpx.Response(404)

    await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu_app",
        feishu_app_id="cli_nav_test",
        feishu_app_secret="sec_nav_test",
        feishu_receive_id="ou_nav_owner",
        feishu_allowed_open_ids="ou_nav_owner",
    )

    # Seed 6 open incidents (tests pagination: page 1 has 4, page 2 has 2)
    for i in range(6):
        session.add(
            Incident(
                id=f"inc_nav_{i}",
                dedup_key=f"nav_err_{i}",
                fingerprint=f"fp_{i}",
                kind="task_failure",
                severity="error",
                title=f"测试任务异常 #{i + 1}",
                message=f"异常详情 {i + 1}",
                status="open",
                notification_status="sent",
            )
        )
    # Seed watchlist entry
    ct = CatalogTarget(
        id="ct_nav_1",
        source="watchlist",
        media_type=MediaType.movie,
        title="奥本海默",
        year=2023,
        tmdb_id="872585",
        status=CatalogTargetStatus.pending,
    )
    wl = WatchlistEntry(id="wl_nav_1", target_id="ct_nav_1", paused=False)
    session.add_all([ct, wl])
    await session.commit()

    class _FakePlayingEmby:
        enabled = True

        async def list_sessions(self):
            return [
                {
                    "Id": "sess_1",
                    "UserName": "alice",
                    "DeviceName": "Apple TV",
                    "Client": "Infuse",
                    "PlayState": {"PositionTicks": 30 * 600_000_000, "IsPaused": False},
                    "NowPlayingItem": {
                        "Id": "emby_1",
                        "Type": "Movie",
                        "Name": "盗梦空间",
                        "ProductionYear": 2010,
                        "RunTimeTicks": 120 * 600_000_000,
                        "MediaStreams": [
                            {"Type": "Video", "Width": 3840, "Height": 2160, "Codec": "hevc", "VideoRangeType": "HDR"}
                        ],
                    },
                }
            ]

    dispatcher = FeishuBotDispatcher(
        transport=httpx.MockTransport(handler),
        emby_client_factory=lambda _s: _FakePlayingEmby(),
    )

    def _cb_payload(ev_id: str, value: dict, *, option: str | None = None) -> dict:
        action: dict = {"value": value}
        if option is not None:
            action["option"] = option
        return {
            "header": {"event_id": ev_id, "event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": "ou_nav_owner"},
                "context": {"open_chat_id": "oc_nav_1", "open_message_id": "om_card_nav"},
                "action": action,
            },
        }

    # 1. Navigate to Playing panel in-place
    r_play = await dispatcher.handle_ws_event("event", _cb_payload("ev_p1", {"action": "nav_panel", "panel": "playing"}))
    assert r_play and r_play["card"]["type"] == "raw"
    play_card = r_play["card"]["data"]
    assert play_card["schema"] == "2.0"
    assert "盗梦空间" in _card_markdown_text(play_card)
    assert "25%" in _card_markdown_text(play_card)

    # 2. Navigate to Incidents page 1 and page 2 in-place
    r_inc1 = await dispatcher.handle_ws_event(
        "event", _cb_payload("ev_i1", {"action": "nav_panel", "panel": "incidents", "page": 1, "status_filter": "open"})
    )
    assert r_inc1 and r_inc1["card"]["type"] == "raw"
    assert "共 6 条" in r_inc1["card"]["data"]["header"]["title"]["content"]
    inc1_btns = _card_buttons(r_inc1["card"]["data"])
    assert any("1 / 2" in btn["text"]["content"] for btn in inc1_btns)
    ack_all_btn = next((b for b in inc1_btns if _button_action_value(b).get("action") == "incidents_acknowledge_all"), None)
    assert ack_all_btn is not None and ack_all_btn["text"]["content"] == "全部忽略" and "confirm" in ack_all_btn
    assert all(_button_action_value(b).get("action") != "incidents_resolve_all" for b in inc1_btns)

    r_inc2 = await dispatcher.handle_ws_event(
        "event", _cb_payload("ev_i2", {"action": "nav_panel", "panel": "incidents", "page": 2, "status_filter": "open"})
    )
    assert any("2 / 2" in btn["text"]["content"] for btn in _card_buttons(r_inc2["card"]["data"]))

    # 3. Resolve one incident from a push card -> returns handled card in-place
    r_push_res = await dispatcher.handle_ws_event(
        "event",
        _cb_payload("ev_i3", {"action": "incident_action", "incident_id": "inc_nav_0", "op": "resolve", "from_card": "push"}),
    )
    assert r_push_res and "已标记解决" in r_push_res["card"]["data"]["header"]["title"]["content"]
    session.expire_all()
    inc0 = await session.get(Incident, "inc_nav_0")
    assert inc0 is not None and inc0.status == "resolved"

    # 4. Acknowledge all remaining open incidents -> open panel becomes empty green card, rows become acknowledged
    r_all = await dispatcher.handle_ws_event("event", _cb_payload("ev_i4", {"action": "incidents_acknowledge_all"}))
    assert r_all and r_all["card"]["data"]["header"]["template"] == "green"
    assert "共 0 条" in r_all["card"]["data"]["header"]["title"]["content"]
    session.expire_all()
    inc1 = await session.get(Incident, "inc_nav_1")
    assert inc1 is not None and inc1.status == "acknowledged" and inc1.resolved_at is None

    # 5. Watchlist pause & remove in-place
    r_wl_pause = await dispatcher.handle_ws_event(
        "event", _cb_payload("ev_w1", {"action": "watchlist_action", "entry_id": "wl_nav_1", "op": "pause", "page": 1})
    )
    assert r_wl_pause and "已暂停" in _card_markdown_text(r_wl_pause["card"]["data"])
    r_wl_rm = await dispatcher.handle_ws_event(
        "event", _cb_payload("ev_w2", {"action": "watchlist_action", "entry_id": "wl_nav_1", "op": "remove", "page": 1})
    )
    assert r_wl_rm and "目前为空" in _card_markdown_text(r_wl_rm["card"]["data"])

    # 6. Settings panel -> Tasks sub-panel -> back to Settings & issue one-time invite code in-place
    r_settings = await dispatcher.handle_ws_event(
        "event", _cb_payload("ev_set_1", {"action": "nav_panel", "panel": "settings"})
    )
    assert r_settings and r_settings["card"]["type"] == "raw"
    settings_card = r_settings["card"]["data"]
    assert "设置" in settings_card["header"]["title"]["content"]
    settings_btns = _card_buttons(settings_card)
    assert any(_button_action_value(b).get("action") == "issue_member_invite_code" and "获取口令" in b["text"]["content"] for b in settings_btns)
    assert any(_button_action_value(b).get("panel") == "tasks" and "后台任务" in b["text"]["content"] for b in settings_btns)

    r_tasks_view = await dispatcher.handle_ws_event(
        "event", _cb_payload("ev_set_tasks", {"action": "nav_panel", "panel": "tasks"})
    )
    assert r_tasks_view and "后台定时任务" in r_tasks_view["card"]["data"]["header"]["title"]["content"]
    tasks_btns = _card_buttons(r_tasks_view["card"]["data"])
    assert any(_button_action_value(b).get("panel") == "settings" and "返回设置" in b["text"]["content"] for b in tasks_btns)

    r_issue = await dispatcher.handle_ws_event(
        "event", _cb_payload("ev_set_issue", {"action": "issue_member_invite_code"})
    )
    assert r_issue and r_issue["toast"]["type"] == "success"
    await asyncio.gather(*list(dispatcher._background_tasks))
    issue_card = r_issue["card"]["data"]
    assert issue_card["header"]["template"] == "green"
    issue_md = _card_markdown_text(issue_card)
    assert "已生成普通用户邀请口令" in issue_md
    import re as _re
    m_code = _re.search(r"加入\s+([A-Z0-9]{8})", issue_md)
    assert m_code is not None
    issued_code = m_code.group(1)
    assert sent_texts_nav == [f"加入 {issued_code}"]

    # Trigger scheduled task in-place
    r_task = await dispatcher.handle_ws_event(
        "event", _cb_payload("ev_t1", {"action": "run_task", "task_key": "tmdb_sync"})
    )
    assert r_task and r_task["toast"]["type"] == "success"
    session.expire_all()
    ts = await session.get(TaskState, "tmdb_sync")
    assert ts is not None and ts.run_requested is True

    # Issued invite code from Feishu Settings works end-to-end for a stranger joining search-only role
    from internal.incidents import consume_feishu_member_invite_code
    assert await consume_feishu_member_invite_code(session, issued_code) is True
    assert await consume_feishu_member_invite_code(session, issued_code) is False


@pytest.mark.asyncio
async def test_card_v2_form_search_results_filter_pagination_and_native_confirm(session):
    from datetime import timedelta
    from internal.db.models import (
        DirectedSearchJob,
        DirectedSearchJobStatus,
        DirectedSearchResult,
        DirectedSearchResultStatus,
    )

    _TOKEN_CACHE.clear()
    clear_feishu_media_caches()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-sr", "expire": 7200})
        if "/open-apis/im/v1/messages" in request.url.path:
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_sr_1"}})
        return httpx.Response(404)

    await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu_app",
        feishu_app_id="cli_sr_test",
        feishu_app_secret="sec_sr_test",
        feishu_receive_id="ou_sr_owner",
        feishu_allowed_open_ids="ou_sr_owner",
    )

    job = DirectedSearchJob(
        id="job_page_1",
        title="三体",
        media_type=MediaType.tv,
        year=2023,
        tmdb_id="197067",
        mode="new",
        scope="item",
        status=DirectedSearchJobStatus.success,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
    )
    results = [
        DirectedSearchResult(
            id="res_p_1",
            job_id="job_page_1",
            share_url="https://pan.quark.cn/s/aaa111",
            share_id="aaa111",
            share_file_id="f1",
            candidate_title="三体 4K 完整版",
            filename="ThreeBody.S01E01.2160p.mkv",
            file_size=4_500_000_000,
            parsed_specs=json.dumps({"resolution": "4K", "hdr": "HDR"}),
            coverage_status="complete",
            coverage_detail=json.dumps({"expected_total": 30, "found_total": 30, "missing_total": 0, "coverage_percent": 100.0}),
            status=DirectedSearchResultStatus.verified,
        ),
        DirectedSearchResult(
            id="res_p_2",
            job_id="job_page_1",
            share_url="https://pan.quark.cn/s/bbb222",
            share_id="bbb222",
            share_file_id="f2",
            candidate_title="三体 1080p 完整版",
            filename="ThreeBody.S01E01.1080p.mkv",
            file_size=1_500_000_000,
            parsed_specs=json.dumps({"resolution": "1080p"}),
            coverage_status="complete",
            coverage_detail=json.dumps({"expected_total": 30, "found_total": 30, "missing_total": 0, "coverage_percent": 100.0}),
            status=DirectedSearchResultStatus.verified,
        ),
        DirectedSearchResult(
            id="res_p_3",
            job_id="job_page_1",
            share_url="https://pan.quark.cn/s/ccc333",
            share_id="ccc333",
            share_file_id="f3",
            candidate_title="三体 1080p 备选",
            filename="ThreeBody.Alt.1080p.mkv",
            file_size=1_200_000_000,
            parsed_specs=json.dumps({"resolution": "1080p"}),
            coverage_status="complete",
            coverage_detail=json.dumps({"expected_total": 30, "found_total": 30, "missing_total": 0, "coverage_percent": 100.0}),
            status=DirectedSearchResultStatus.verified,
        ),
        DirectedSearchResult(
            id="res_p_4",
            job_id="job_page_1",
            share_url="https://pan.quark.cn/s/ddd444",
            share_id="ddd444",
            share_file_id="f4",
            candidate_title="三体 4K 缺1集版本",
            filename="ThreeBody.Partial.2160p.mkv",
            file_size=3_800_000_000,
            parsed_specs=json.dumps({"resolution": "4K"}),
            coverage_status="partial",
            coverage_detail=json.dumps(
                {"expected_total": 30, "found_total": 29, "missing_total": 1, "coverage_percent": 96.7, "missing_ranges": ["S01E15"]}
            ),
            status=DirectedSearchResultStatus.unconfirmed,
        ),
    ]
    session.add_all([job, *results])
    await session.commit()

    dispatcher = FeishuBotDispatcher(transport=httpx.MockTransport(handler))

    # Page 1 shows 3 results & page 1/2 indicator
    r1 = await dispatcher.handle_ws_event(
        "event",
        {
            "header": {"event_id": "ev_sr_p1", "event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": "ou_sr_owner"},
                "context": {"open_chat_id": "oc_sr_1", "open_message_id": "om_sr_card"},
                "action": {"value": {"action": "search_results_view", "job_id": "job_page_1", "page": 1}},
            },
        },
    )
    assert r1 and r1["card"]["type"] == "raw"
    assert any("1 / 2" in btn["text"]["content"] for btn in _card_buttons(r1["card"]["data"]))

    # Page 2 shows the partial candidate with native Card 2.0 confirm popup!
    r2 = await dispatcher.handle_ws_event(
        "event",
        {
            "header": {"event_id": "ev_sr_p2", "event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": "ou_sr_owner"},
                "context": {"open_chat_id": "oc_sr_1", "open_message_id": "om_sr_card"},
                "action": {"value": {"action": "search_results_view", "job_id": "job_page_1", "page": 2}},
            },
        },
    )
    p2_btns = _card_buttons(r2["card"]["data"])
    partial_btn = next((b for b in p2_btns if _button_action_value(b).get("allow_partial") is True), None)
    assert partial_btn is not None
    assert "confirm" in partial_btn
    assert "S01E15" in partial_btn["confirm"]["text"]["content"]

    # Dropdown select_static filter "4k" returns only the 2 4K results on 1 page
    r_4k = await dispatcher.handle_ws_event(
        "event",
        {
            "header": {"event_id": "ev_sr_4k", "event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": "ou_sr_owner"},
                "context": {"open_chat_id": "oc_sr_1", "open_message_id": "om_sr_card"},
                "action": {
                    "value": {"action": "search_results_view", "job_id": "job_page_1", "page": 1},
                    "option": "4k",
                },
            },
        },
    )
    md_4k = _card_markdown_text(r_4k["card"]["data"])
    assert "当前筛选命中 `2` 条" in md_4k
    assert "2160p" in md_4k
    assert "1080p" not in md_4k

    # Embedded Card 2.0 form submission triggers search with form_value (even without action.value)
    triggered_calls: list[tuple[str, str | None]] = []

    async def _fake_start_search(client, *, title_query, media_type_hint=None, **kwargs):
        triggered_calls.append((title_query, media_type_hint))

    dispatcher._start_search = _fake_start_search  # type: ignore[method-assign]
    r_form = await dispatcher.handle_ws_event(
        "event",
        {
            "header": {"event_id": "ev_sr_form", "event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": "ou_sr_owner"},
                "context": {"open_chat_id": "oc_sr_1", "open_message_id": "om_home_card"},
                "action": {
                    "name": "quick_search_submit",
                    "value": {},
                    "form_value": {"query": "凡人修仙传", "media_type": "anime"},
                },
            },
        },
    )
    assert r_form and r_form["toast"]["type"] == "info"
    await asyncio.gather(*list(dispatcher._background_tasks))
    assert triggered_calls == [("凡人修仙传", "anime")]


@pytest.mark.asyncio
async def test_media_candidates_multi_poster_and_in_place_pagination(session):
    from datetime import timedelta
    from internal.db.models import DirectedSearchJob, DirectedSearchJobStatus

    _TOKEN_CACHE.clear()
    clear_feishu_media_caches()
    jpeg_bytes = _tiny_jpeg_bytes()
    uploaded_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal uploaded_count
        if request.url.host == "image.tmdb.org":
            return httpx.Response(200, content=jpeg_bytes, headers={"content-type": "image/jpeg"})
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-cand", "expire": 7200})
        if request.url.path.endswith("/open-apis/im/v1/images"):
            uploaded_count += 1
            return httpx.Response(200, json={"code": 0, "data": {"image_key": f"img_cand_{uploaded_count}"}})
        return httpx.Response(404)

    await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu_app",
        feishu_app_id="cli_cand_test",
        feishu_app_secret="sec_cand_test",
        feishu_receive_id="ou_cand_owner",
        feishu_allowed_open_ids="ou_cand_owner",
    )

    candidates = [
        {"id": 101, "media_type": "movie", "title": "沙丘 3", "release_date": "2026-12-18", "vote_average": 7.4, "poster_path": "/dune3.jpg", "overview": "保罗成为皇帝"},
        {"id": 102, "media_type": "tv", "title": "沙丘：预言", "first_air_date": "2024-11-17", "vote_average": 7.2, "poster_path": "/dune_prophecy.jpg", "overview": "姐妹会起源"},
        {"id": 103, "media_type": "movie", "title": "沙丘", "release_date": "2021-10-22", "vote_average": 7.8, "poster_path": "/dune1.jpg", "overview": "厄拉科斯冒险"},
        {"id": 104, "media_type": "tv", "title": "沙丘魔堡 2000", "first_air_date": "2000-12-03", "vote_average": 6.8, "poster_path": "/dune2000.jpg", "overview": "迷你剧版本"},
        {"id": 105, "media_type": "movie", "title": "沙丘 2", "release_date": "2024-03-01", "vote_average": 8.1, "poster_path": "/dune2.jpg", "overview": "弗雷曼人结盟"},
        {"id": 106, "media_type": "tv", "title": "沙丘之子", "first_air_date": "2003-03-16", "vote_average": 6.9, "poster_path": "/dune_children.jpg", "overview": "帝国继承之战"},
        {"id": 107, "media_type": "movie", "title": "沙丘 1984", "release_date": "1984-12-14", "vote_average": 6.3, "poster_path": "/dune1984.jpg", "overview": "大卫林奇经典版"},
        {"id": 108, "media_type": "movie", "title": "佐杜洛夫斯基的沙丘", "release_date": "2013-05-18", "vote_average": 7.9, "poster_path": "", "overview": "无海报降级测试"},
    ]
    job = DirectedSearchJob(
        id="job_cand_dune",
        title="沙丘",
        mode="new",
        scope="item",
        status=DirectedSearchJobStatus.failed,
        metadata_candidates=json.dumps(candidates, ensure_ascii=False),
        expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
    )
    session.add(job)
    await session.commit()

    dispatcher = FeishuBotDispatcher(transport=httpx.MockTransport(handler))

    def _cand_cb(ev_id: str, page: int) -> dict:
        return {
            "header": {"event_id": ev_id, "event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": "ou_cand_owner"},
                "context": {"open_chat_id": "oc_cand_1", "open_message_id": "om_cand_card"},
                "action": {"value": {"action": "media_candidates_view", "job_id": "job_cand_dune", "page": page}},
            },
        }

    # Page 1: 6 candidates, each with its own poster image & inline select button
    r1 = await dispatcher.handle_ws_event("event", _cand_cb("ev_cand_p1", 1))
    assert r1 and r1["card"]["type"] == "raw"
    c1 = r1["card"]["data"]
    assert "共匹配 8 部作品 · 第 1/2 页" in c1["header"]["subtitle"]["content"]
    assert len(_card_images(c1)) == 6
    md1 = _card_markdown_text(c1)
    assert "沙丘 3" in md1 and "沙丘 2" in md1 and "沙丘之子" in md1
    assert "沙丘 1984" not in md1
    p1_btns = _card_buttons(c1)
    sel_btns1 = [b for b in p1_btns if _button_action_value(b).get("action") == "select_media"]
    assert len(sel_btns1) == 6
    assert sel_btns1[0]["type"] == "primary_filled"
    assert sel_btns1[1]["type"] == "default"
    assert any("1 / 2" in b["text"]["content"] for b in p1_btns)
    assert uploaded_count == 6

    # Page 2: 2 remaining candidates (#7 with poster, #8 gracefully degraded without poster)
    r2 = await dispatcher.handle_ws_event("event", _cand_cb("ev_cand_p2", 2))
    assert r2 and r2["card"]["type"] == "raw"
    c2 = r2["card"]["data"]
    assert "第 2/2 页" in c2["header"]["subtitle"]["content"]
    assert len(_card_images(c2)) == 1
    md2 = _card_markdown_text(c2)
    assert "7. [电影] 《沙丘 1984》" in md2 and "8. [电影] 《佐杜洛夫斯基的沙丘》" in md2
    p2_btns = _card_buttons(c2)
    sel_btns2 = [b for b in p2_btns if _button_action_value(b).get("action") == "select_media"]
    assert len(sel_btns2) == 2
    assert all(b["type"] == "default" for b in sel_btns2)
    assert any("2 / 2" in b["text"]["content"] for b in p2_btns)
    assert uploaded_count == 7

    # Returning to Page 1 reuses cached poster img_keys without re-uploading
    r1_again = await dispatcher.handle_ws_event("event", _cand_cb("ev_cand_p1_again", 1))
    assert r1_again and len(_card_images(r1_again["card"]["data"])) == 6
    assert uploaded_count == 7


@pytest.mark.asyncio
async def test_member_invite_code_isolation_and_anti_privilege_escalation(session):
    _TOKEN_CACHE.clear()
    clear_feishu_media_caches()
    sent_cards: list[dict] = []
    sent_texts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-inv", "expire": 7200})
        if "/open-apis/im/v1/messages" in request.url.path:
            body = json.loads(request.content.decode("utf-8"))
            if body.get("msg_type") == "text":
                sent_texts.append(json.loads(body["content"]).get("text", ""))
                return httpx.Response(200, json={"code": 0, "data": {"message_id": f"om_txt_{len(sent_texts)}"}})
            sent_cards.append(json.loads(body["content"]))
            return httpx.Response(200, json={"code": 0, "data": {"message_id": f"om_inv_{len(sent_cards)}"}})
        return httpx.Response(404)

    await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu_app",
        feishu_app_id="cli_inv_test",
        feishu_app_secret="sec_inv_test",
        feishu_receive_id="ou_admin_1",
        feishu_allowed_open_ids="ou_admin_1",
    )
    admin_code = (await issue_feishu_bind_code(session))["code"]
    member_code = (await issue_feishu_member_invite_code(session))["code"]
    await session.commit()

    dispatcher = FeishuBotDispatcher(transport=httpx.MockTransport(handler))

    async def _send_text(ev_id: str, open_id: str, text: str) -> dict:
        sent_cards.clear()
        sent_texts.clear()
        await dispatcher.handle_ws_event(
            "event",
            {
                "header": {"event_id": ev_id, "event_type": "im.message.receive_v1"},
                "event": {
                    "sender": {"sender_type": "user", "sender_id": {"open_id": open_id}},
                    "message": {
                        "message_id": f"msg_{ev_id}",
                        "message_type": "text",
                        "chat_id": f"oc_{open_id}",
                        "chat_type": "p2p",
                        "content": json.dumps({"text": text}, ensure_ascii=False),
                    },
                },
            },
        )
        await asyncio.gather(*list(dispatcher._background_tasks))
        assert len(sent_cards) == 1
        return sent_cards[0]

    # 1. Existing admin whitelist non-empty: stranger CANNOT bind as admin even with an admin bind code
    c_attack1 = await _send_text("ev_inv_atk1", "ou_guest_1", f"绑定 {admin_code}")
    assert "无权操作" in c_attack1["header"]["title"]["content"]
    session.expire_all()
    cfg = await notification_config(session)
    assert cfg["feishu_allowed_open_ids"] == "ou_admin_1"
    assert cfg["feishu_receive_id"] == "ou_admin_1"
    assert cfg["feishu_search_only_open_ids"] == ""

    # 2. Cross-code attack: admin bind code CANNOT redeem `加入 <code_>`
    c_attack2 = await _send_text("ev_inv_atk2", "ou_guest_1", f"加入 {admin_code}")
    assert "邀请口令无效或已过期" in c_attack2["header"]["title"]["content"]

    # 3. Cross-code attack: member invite code CANNOT redeem `绑定 <code_>`
    c_attack3 = await _send_text("ev_inv_atk3", "ou_guest_1", f"绑定 {member_code}")
    assert "无权操作" in c_attack3["header"]["title"]["content"]

    # 4. Existing admin sending `加入 <member_code>` does NOT burn the code and does NOT downgrade admin
    c_admin_noop = await _send_text("ev_inv_admin", "ou_admin_1", f"加入 {member_code}")
    assert "你已是管理员" in c_admin_noop["header"]["title"]["content"]

    # 5. Stranger redeems member invite code -> joins search-only whitelist only (admin & receive_id untouched)
    c_joined = await _send_text("ev_inv_join1", "ou_guest_1", f"加入 {member_code}")
    assert "已加入 StreamWeave 搜片助手" in c_joined["header"]["title"]["content"]
    session.expire_all()
    cfg = await notification_config(session)
    assert cfg["feishu_allowed_open_ids"] == "ou_admin_1"
    assert cfg["feishu_receive_id"] == "ou_admin_1"
    assert cfg["feishu_search_only_open_ids"] == "ou_guest_1"

    # 6. One-time code is burned: second stranger reusing the same code is rejected
    c_reused = await _send_text("ev_inv_join2", "ou_guest_2", f"加入 {member_code}")
    assert "邀请口令无效或已过期" in c_reused["header"]["title"]["content"]
    session.expire_all()
    cfg = await notification_config(session)
    assert cfg["feishu_search_only_open_ids"] == "ou_guest_1"

    # 7. Admin issues a fresh invite code right inside Feishu via `获取口令` -> standalone text sent; guest_2 joins with bare 8-char code
    c_feishu_issue = await _send_text("ev_inv_issue_feishu", "ou_admin_1", "获取口令")
    assert "设置" in c_feishu_issue["header"]["title"]["content"]
    issue_md = _card_markdown_text(c_feishu_issue)
    import re as _re
    m_feishu = _re.search(r"加入\s+([A-Z0-9]{8})", issue_md)
    assert m_feishu is not None
    feishu_code = m_feishu.group(1)
    assert sent_texts == [f"加入 {feishu_code}"]

    # Bare admin bind code MUST NOT grant any access to a stranger
    c_bare_admin_atk = await _send_text("ev_inv_bare_atk", "ou_guest_2", admin_code)
    assert "无权操作" in c_bare_admin_atk["header"]["title"]["content"]

    # Bare 8-char member invite code (without `加入 ` prefix) redeems cleanly for a stranger
    c_joined2 = await _send_text("ev_inv_join3", "ou_guest_2", feishu_code)
    assert "已加入 StreamWeave 搜片助手" in c_joined2["header"]["title"]["content"]
    session.expire_all()
    cfg = await notification_config(session)
    assert cfg["feishu_allowed_open_ids"] == "ou_admin_1"
    assert cfg["feishu_receive_id"] == "ou_admin_1"
    assert set(cfg["feishu_search_only_open_ids"].split(",")) == {"ou_guest_1", "ou_guest_2"}


@pytest.mark.asyncio
async def test_search_only_member_strict_permissions_and_existing_library_protection(session):
    from datetime import timedelta
    from internal.db.models import (
        DirectedSearchApplication,
        DirectedSearchJob,
        DirectedSearchJobStatus,
        DirectedSearchResult,
        DirectedSearchResultStatus,
    )

    _TOKEN_CACHE.clear()
    clear_feishu_media_caches()
    sent_cards: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-perm", "expire": 7200})
        if "/open-apis/im/v1/messages" in request.url.path:
            body = json.loads(request.content.decode("utf-8"))
            sent_cards.append(json.loads(body["content"]))
            return httpx.Response(200, json={"code": 0, "data": {"message_id": f"om_perm_{len(sent_cards)}"}})
        return httpx.Response(404)

    await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu_app",
        feishu_app_id="cli_perm_test",
        feishu_app_secret="sec_perm_test",
        feishu_receive_id="ou_admin_perm",
        feishu_allowed_open_ids="ou_admin_perm",
        feishu_search_only_open_ids="ou_member_perm",
    )

    existing_movie = MediaItem(
        id="mi_existing_dune2",
        media_type=MediaType.movie,
        title="沙丘 2",
        year=2024,
        tmdb_id="693134",
        status=ItemStatus.active,
    )
    session.add(existing_movie)

    # Disambiguation job containing both an existing library movie (693134) and a brand new movie (999999)
    cand_job = DirectedSearchJob(
        id="job_perm_cand",
        title="沙丘",
        mode="new",
        scope="item",
        status=DirectedSearchJobStatus.failed,
        metadata_candidates=json.dumps(
            [
                {"id": 693134, "media_type": "movie", "title": "沙丘 2", "release_date": "2024-03-01", "vote_average": 8.1},
                {"id": 999999, "media_type": "movie", "title": "沙丘 3", "release_date": "2026-12-18", "vote_average": 7.5},
            ],
            ensure_ascii=False,
        ),
        expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
    )
    # Search result job for a brand new movie (allowed for member, but no watchlist/console buttons)
    new_job = DirectedSearchJob(
        id="job_perm_new",
        title="星际穿越2",
        year=2026,
        tmdb_id="888888",
        media_type=MediaType.movie,
        mode="new",
        scope="item",
        status=DirectedSearchJobStatus.success,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
    )
    new_res = DirectedSearchResult(
        id="res_perm_new_1",
        job_id="job_perm_new",
        share_url="https://pan.quark.cn/s/permnew1",
        candidate_title="星际穿越2 2160p",
        filename="Interstellar.2.2026.2160p.mkv",
        file_size=10 * 1024 ** 3,
        status=DirectedSearchResultStatus.verified,
        coverage_status="complete",
        parsed_specs=json.dumps({"resolution": "2160p"}),
        coverage_detail=json.dumps({"found_total": 1, "expected_total": 1, "coverage_percent": 100}),
    )
    # Search result job for an existing movie (blocked for member across all guards, allowed for admin)
    existing_job = DirectedSearchJob(
        id="job_perm_existing",
        title="沙丘 2",
        year=2024,
        tmdb_id="693134",
        media_type=MediaType.movie,
        media_item_id="mi_existing_dune2",
        mode="upgrade",
        scope="item",
        status=DirectedSearchJobStatus.success,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
    )
    existing_res = DirectedSearchResult(
        id="res_perm_existing_1",
        job_id="job_perm_existing",
        share_url="https://pan.quark.cn/s/permexist1",
        candidate_title="沙丘2 2160p",
        filename="Dune.Part.Two.2024.2160p.mkv",
        file_size=20 * 1024 ** 3,
        status=DirectedSearchResultStatus.verified,
        coverage_status="complete",
        parsed_specs=json.dumps({"resolution": "2160p"}),
        coverage_detail=json.dumps({"found_total": 1, "expected_total": 1, "coverage_percent": 100}),
    )
    # Empty search job (for verifying member cannot see watchlist_add or return-to-console)
    empty_job = DirectedSearchJob(
        id="job_perm_empty",
        title="未知新片",
        year=2026,
        tmdb_id="777777",
        media_type=MediaType.movie,
        mode="new",
        scope="item",
        status=DirectedSearchJobStatus.success,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
    )
    session.add_all([cand_job, new_job, new_res, existing_job, existing_res, empty_job])
    await session.commit()

    dispatcher = FeishuBotDispatcher(transport=httpx.MockTransport(handler))

    async def _member_text(ev_id: str, text: str) -> dict:
        sent_cards.clear()
        await dispatcher.handle_ws_event(
            "event",
            {
                "header": {"event_id": ev_id, "event_type": "im.message.receive_v1"},
                "event": {
                    "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_member_perm"}},
                    "message": {
                        "message_id": f"msg_{ev_id}",
                        "message_type": "text",
                        "chat_id": "oc_member_p2p",
                        "chat_type": "p2p",
                        "content": json.dumps({"text": text}, ensure_ascii=False),
                    },
                },
            },
        )
        await asyncio.gather(*list(dispatcher._background_tasks))
        assert len(sent_cards) == 1
        return sent_cards[0]

    # 1. All admin text commands are blocked for search-only members
    for idx, cmd in enumerate(
        ["面板", "告警", "在播", "状态", "想看", "任务", "设置", "获取口令", "口令", "豆瓣", "豆瓣想看", "豆瓣扫码", "修复 沙丘", "绑定"]
    ):
        c = await _member_text(f"ev_perm_blk_{idx}", cmd)
        assert "权限不足" in c["header"]["title"]["content"], f"cmd={cmd} was not blocked"

    # 2. Help text & bottom menu click return the search-guest welcome card (no dashboard/buttons)
    c_help = await _member_text("ev_perm_help", "帮助")
    assert "搜片助手" in c_help["header"]["title"]["content"]
    assert _card_buttons(c_help) == []

    sent_cards.clear()
    await dispatcher.handle_ws_event(
        "event",
        {
            "header": {"event_id": "ev_perm_menu", "event_type": "application.bot.menu_v6"},
            "event": {
                "event_key": "menu_incidents",
                "operator": {"operator_id": {"open_id": "ou_member_perm"}},
            },
        },
    )
    await asyncio.gather(*list(dispatcher._background_tasks))
    assert len(sent_cards) == 1 and "搜片助手" in sent_cards[0]["header"]["title"]["content"]

    def _cb(ev_id: str, open_id: str, action_val: dict) -> dict:
        return {
            "header": {"event_id": ev_id, "event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": open_id},
                "context": {"open_chat_id": "oc_member_p2p", "open_message_id": "om_perm_card"},
                "action": {"value": action_val},
            },
        }

    # 3. All admin card callbacks are hard-rejected for search-only members
    for idx, bad_action in enumerate(
        [
            {"action": "nav_panel", "panel": "home"},
            {"action": "nav_panel", "panel": "settings"},
            {"action": "nav_panel", "panel": "douban_wish"},
            {"action": "nav_panel", "panel": "douban_wish_config"},
            {"action": "nav_panel", "panel": "douban_wish_items", "page": 1},
            {"action": "issue_member_invite_code"},
            {"action": "douban_qr_start"},
            {"action": "douban_wish_toggle", "key": "task_enabled"},
            {"action": "douban_wish_set_emby_user", "user_id": "u1"},
            {"action": "douban_wish_save_config"},
            {"action": "douban_wish_clear_cookie"},
            {"action": "douban_wish_sync_now"},
            {"action": "douban_wish_sync_emby"},
            {"action": "douban_wish_test"},
            {"action": "douban_wish_retry_match", "wish_id": "dw_1"},
            {"action": "incident_action", "incident_id": "inc_1", "op": "resolve"},
            {"action": "incidents_acknowledge_all"},
            {"action": "watchlist_add", "tmdb_id": "777777", "media_type": "movie", "title": "未知新片"},
            {"action": "watchlist_action", "entry_id": "wl_1", "op": "remove"},
            {"action": "run_task", "task_key": "tmdb_sync"},
            {"action": "bind_here"},
            {"action": "retry_repair", "media_file_id": "mf_1"},
            {"action": "search_title", "title": "沙丘 2", "media_item_id": "mi_existing_dune2"},
        ]
    ):
        resp = await dispatcher.handle_ws_event("event", _cb(f"ev_cb_blk_{idx}", "ou_member_perm", bad_action))
        assert resp and resp["toast"]["type"] == "error", f"action={bad_action} was not blocked"
        assert "card" not in resp

    # 4. Candidate card for member marks in-library title and hides "返回控制台"
    r_cand = await dispatcher.handle_ws_event(
        "event",
        _cb("ev_cb_cand", "ou_member_perm", {"action": "media_candidates_view", "job_id": "job_perm_cand", "page": 1}),
    )
    assert r_cand and r_cand["card"]["type"] == "raw"
    cand_card = r_cand["card"]["data"]
    assert "已在库" in _card_markdown_text(cand_card)
    cand_btns = _card_buttons(cand_card)
    assert any("已在库" in b["text"]["content"] for b in cand_btns)
    assert all(_button_action_value(b).get("action") != "nav_panel" for b in cand_btns)

    # 5. Guard 1: member selecting existing title in disambiguation immediately returns "already in library" card
    r_sel_exist = await dispatcher.handle_ws_event(
        "event",
        _cb(
            "ev_cb_sel_exist",
            "ou_member_perm",
            {"action": "select_media", "job_id": "job_perm_cand", "tmdb_id": "693134", "media_type": "movie"},
        ),
    )
    assert r_sel_exist and r_sel_exist["card"]["type"] == "raw"
    assert "媒体库中已有" in r_sel_exist["card"]["data"]["header"]["title"]["content"]
    assert _card_buttons(r_sel_exist["card"]["data"]) == []

    # 6. Search results for a NEW title: member sees apply button, NO watchlist_add, NO nav_panel
    r_new = await dispatcher.handle_ws_event(
        "event",
        _cb("ev_cb_new", "ou_member_perm", {"action": "search_results_view", "job_id": "job_perm_new", "page": 1}),
    )
    assert r_new and r_new["card"]["type"] == "raw"
    new_btns = _card_buttons(r_new["card"]["data"])
    assert any(_button_action_value(b).get("action") == "apply_result" for b in new_btns)
    assert all(_button_action_value(b).get("action") not in {"nav_panel", "watchlist_add"} for b in new_btns)

    # Empty search results for member: NO watchlist_add, NO nav_panel
    r_empty = await dispatcher.handle_ws_event(
        "event",
        _cb("ev_cb_empty", "ou_member_perm", {"action": "search_results_view", "job_id": "job_perm_empty", "page": 1}),
    )
    assert r_empty and r_empty["card"]["type"] == "raw"
    assert _card_buttons(r_empty["card"]["data"]) == []

    # Cancel card for member: NO nav_panel button
    r_cancel = await dispatcher.handle_ws_event("event", _cb("ev_cb_cancel", "ou_member_perm", {"action": "cancel_card"}))
    assert r_cancel and _card_buttons(r_cancel["card"]["data"]) == []

    # 7. Guard 2: search_results_view on existing library job -> member gets "already in library", admin gets upgrade card
    r_exist_member = await dispatcher.handle_ws_event(
        "event",
        _cb("ev_cb_exist_m", "ou_member_perm", {"action": "search_results_view", "job_id": "job_perm_existing", "page": 1}),
    )
    assert r_exist_member and "媒体库中已有" in r_exist_member["card"]["data"]["header"]["title"]["content"]
    assert _card_buttons(r_exist_member["card"]["data"]) == []

    r_exist_admin = await dispatcher.handle_ws_event(
        "event",
        _cb("ev_cb_exist_a", "ou_admin_perm", {"action": "search_results_view", "job_id": "job_perm_existing", "page": 1}),
    )
    assert r_exist_admin and "找到 1 个候选源" in r_exist_admin["card"]["data"]["header"]["title"]["content"]
    assert any(_button_action_value(b).get("action") == "apply_result" for b in _card_buttons(r_exist_admin["card"]["data"]))

    # 8. Guard 3: member forcibly invoking apply_result on existing/upgrade job is hard-blocked without creating application
    r_apply_blk = await dispatcher.handle_ws_event(
        "event",
        _cb(
            "ev_cb_apply_blk",
            "ou_member_perm",
            {"action": "apply_result", "job_id": "job_perm_existing", "result_id": "res_perm_existing_1"},
        ),
    )
    assert r_apply_blk and r_apply_blk["toast"]["type"] == "warning"
    assert "媒体库中已有" in r_apply_blk["card"]["data"]["header"]["title"]["content"]
    apps_created = (
        await session.execute(
            select(DirectedSearchApplication).where(DirectedSearchApplication.job_id == "job_perm_existing")
        )
    ).scalars().all()
    assert apps_created == []


@pytest.mark.asyncio
async def test_douban_wish_feishu_panel_qr_login_config_and_items(session, monkeypatch):
    import io
    import time
    from PIL import Image
    from internal.config.runtime import get_effective_settings
    from internal.db.models import (
        AuditLog,
        DoubanWishItem,
        MediaSource,
        SourceStatus,
        SystemEvent,
        SystemSetting,
        TaskState,
    )
    from internal.discovery.douban import DoubanWishEntry, DoubanWishFetchResult
    from internal.discovery.douban_qr import DoubanQRPollResult, DoubanQRSession
    from internal.feishu.media import render_qr_png_bytes

    _TOKEN_CACHE.clear()
    clear_feishu_media_caches()

    # 0. Verify QR PNG bitmap rendering produces valid high-contrast PNG for Feishu upload
    png_bytes = render_qr_png_bytes("https://accounts.douban.com/passport/qrlogin?code=test123")
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    with Image.open(io.BytesIO(png_bytes)) as qr_img:
        assert qr_img.width >= 250 and qr_img.width == qr_img.height

    uploaded_images: list[bytes] = []
    updated_cards: list[tuple[str, dict]] = []
    sent_cards: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-db", "expire": 7200})
        if request.url.path.endswith("/open-apis/im/v1/images"):
            uploaded_images.append(request.content)
            return httpx.Response(200, json={"code": 0, "data": {"image_key": f"img_qr_{len(uploaded_images)}"}})
        if request.method == "PATCH" and "/open-apis/im/v1/messages/" in request.url.path:
            msg_id = request.url.path.rsplit("/", 1)[-1]
            body = json.loads(request.content.decode("utf-8"))
            updated_cards.append((msg_id, json.loads(body["content"])))
            return httpx.Response(200, json={"code": 0, "data": {}})
        if "/open-apis/im/v1/messages" in request.url.path:
            body = json.loads(request.content.decode("utf-8"))
            sent_cards.append(json.loads(body["content"]))
            return httpx.Response(200, json={"code": 0, "data": {"message_id": f"om_db_{len(sent_cards)}"}})
        return httpx.Response(404)

    await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu_app",
        feishu_app_id="cli_db_test",
        feishu_app_secret="sec_db_test",
        feishu_receive_id="ou_db_admin",
        feishu_allowed_open_ids="ou_db_admin",
    )
    # Seed an open douban auth incident so QR confirmation clears it
    session.add(
        Incident(
            id="inc_db_auth",
            dedup_key="douban:auth_failed",
            fingerprint="fp_db_auth",
            kind="douban_auth_failed",
            severity="warning",
            title="豆瓣 Cookie 已过期",
            message="请重新扫码",
            status="open",
            notification_status="sent",
        )
    )
    await session.commit()

    secret_cookie_plain = 'bid=xyz123; dbcl2="98765432:SUPER_SECRET_TOKEN_XYZ"'

    class _FakeQRManager:
        def __init__(self) -> None:
            self.mode = "confirm"
            self.polls: dict[str, int] = {}

        async def start_session(self) -> DoubanQRSession:
            sid = f"qr_sess_{len(self.polls) + 1}"
            self.polls[sid] = 0
            now = time.monotonic()
            return DoubanQRSession(
                session_id=sid,
                code="code_abc",
                login_url=f"https://accounts.douban.com/passport/qrlogin?code={sid}",
                qr_svg_data_url="",
                created_at=now,
                expires_at=now + 300.0,
                cookies={},
            )

        async def poll_session(self, session_id: str) -> DoubanQRPollResult:
            self.polls[session_id] = self.polls.get(session_id, 0) + 1
            step = self.polls[session_id]
            if self.mode == "expire":
                return DoubanQRPollResult(status="expired", message="二维码已过期，请点击刷新重新扫码")
            if step == 1:
                return DoubanQRPollResult(status="pending", message="等待扫码…")
            if step == 2:
                return DoubanQRPollResult(status="scanned", message="手机已扫码，请点击确认登录")
            return DoubanQRPollResult(
                status="confirmed",
                message="豆瓣扫码登录成功（测试影迷 · ID: 98765432），账号 ID 与 Cookie 已自动保存！",
                cookie=secret_cookie_plain,
                user_id="98765432",
                nickname="测试影迷",
            )

    class _FakeEmby:
        enabled = True

        async def list_users(self):
            return [
                {"id": "emby_u_admin", "name": "王野", "is_admin": True, "disabled": False},
                {"id": "emby_u_guest", "name": "客厅电视", "is_admin": False, "disabled": False},
            ]

        async def resolve_target_user(self, preferred_user_id: str = ""):
            users = await self.list_users()
            if preferred_user_id:
                return next((u for u in users if u["id"] == preferred_user_id), None)
            return users[0]

        async def build_primary_item_index(self, *, user_id=None):
            return {"by_streamweave": {"mi_dw_1": "emby_item_1"}, "by_tmdb": {}, "total_indexed": 1}

        async def sync_collection_items(
            self,
            *,
            collection_name: str,
            desired_item_ids: list[str],
            remove_candidate_ids: set[str],
            preferred_user_id: str = "",
        ):
            return {
                "ok": True,
                "created": False,
                "collection_name": collection_name,
                "added": len(desired_item_ids),
                "removed": 0,
                "total": len(desired_item_ids),
                "active_item_ids": desired_item_ids,
                "message": f"合集「{collection_name}」同步完成（新增 {len(desired_item_ids)}，当前共 {len(desired_item_ids)} 部）",
            }

    class _FakeDouban:
        async def user_wish_list(self, uid: str, *, cookie: str = "", limit: int = 50):
            return DoubanWishFetchResult(
                items=[DoubanWishEntry(douban_id="1292052", title="肖申克的救赎", year=1994, douban_type="movie")],
                total=12,
                channel="rexxar_cookie" if cookie else "rexxar_public",
                is_complete_snapshot=True,
                warnings=[],
            )

    qr_mgr = _FakeQRManager()
    dispatcher = FeishuBotDispatcher(
        transport=httpx.MockTransport(handler),
        emby_client_factory=lambda _s: _FakeEmby(),
        douban_client_factory=lambda _s: _FakeDouban(),
        douban_qr_mgr=qr_mgr,
        douban_qr_poll_interval=0.01,
    )

    def _cb(ev_id: str, value: dict, *, option: str | None = None, form_value: dict | None = None, name: str | None = None) -> dict:
        action: dict = {"value": value}
        if option is not None:
            action["option"] = option
        if form_value is not None:
            action["form_value"] = form_value
        if name is not None:
            action["name"] = name
        return {
            "header": {"event_id": ev_id, "event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": "ou_db_admin"},
                "context": {"open_chat_id": "oc_db_1", "open_message_id": "om_db_card"},
                "action": action,
            },
        }

    # 1. Settings panel includes "🎬 豆瓣想看" button
    r_set = await dispatcher.handle_ws_event("event", _cb("ev_dw_set", {"action": "nav_panel", "panel": "settings"}))
    assert r_set and any(
        _button_action_value(b).get("panel") == "douban_wish" and "豆瓣想看" in b["text"]["content"]
        for b in _card_buttons(r_set["card"]["data"])
    )

    # 2. Navigate to Douban Wish panel (initially unbound, red warning because auth incident is open)
    r_dw0 = await dispatcher.handle_ws_event("event", _cb("ev_dw_open0", {"action": "nav_panel", "panel": "douban_wish"}))
    assert r_dw0 and r_dw0["card"]["data"]["header"]["template"] == "red"
    assert "豆瓣想看设置" in r_dw0["card"]["data"]["header"]["title"]["content"]

    # 3. Start Douban QR login -> returns QR card with uploaded PNG img_key; background poll transitions pending -> scanned -> confirmed
    r_qr = await dispatcher.handle_ws_event("event", _cb("ev_dw_qr1", {"action": "douban_qr_start"}))
    assert r_qr and r_qr["card"]["type"] == "raw"
    qr_imgs = _card_images(r_qr["card"]["data"])
    assert len(qr_imgs) == 1 and qr_imgs[0]["img_key"] == "img_qr_1"
    await asyncio.gather(*list(dispatcher._background_tasks))

    # Expect at least 2 PATCH updates: scanned + confirmed (back to Douban Wish panel)
    assert len(updated_cards) >= 2
    assert any("已扫码" in card["header"]["title"]["content"] for _, card in updated_cards)
    final_card = updated_cards[-1][1]
    assert "豆瓣想看设置" in final_card["header"]["title"]["content"]
    final_md = _card_markdown_text(final_card)
    assert "98765432" in final_md
    assert "已加密保存" in final_md
    # Secret cookie MUST NEVER appear in any card text
    assert "SUPER_SECRET_TOKEN_XYZ" not in json.dumps(final_card, ensure_ascii=False)

    # Verify DB persistence: encrypted cookie, user_id, resolved incident, audit log & event
    session.expire_all()
    eff = await get_effective_settings(session)
    assert eff.douban_user_id == "98765432"
    assert eff.douban_cookie == secret_cookie_plain
    raw_cookie_row = await session.get(SystemSetting, "douban_cookie")
    assert raw_cookie_row is not None and raw_cookie_row.is_secret is True and secret_cookie_plain not in raw_cookie_row.value
    auth_inc = await session.get(Incident, "inc_db_auth")
    assert auth_inc is not None and auth_inc.status == "resolved"
    audit_rows = (
        await session.execute(select(AuditLog).where(AuditLog.action == "douban.qr_login_succeeded"))
    ).scalars().all()
    assert len(audit_rows) == 1
    ev_rows = (
        await session.execute(select(SystemEvent).where(SystemEvent.event_type == "douban.qr_login_succeeded"))
    ).scalars().all()
    assert len(ev_rows) == 1

    # 3b. Expired QR flow updates card cleanly without QR image
    updated_cards.clear()
    qr_mgr.mode = "expire"
    r_qr_exp = await dispatcher.handle_ws_event("event", _cb("ev_dw_qr2", {"action": "douban_qr_start"}))
    assert r_qr_exp and len(_card_images(r_qr_exp["card"]["data"])) == 1
    await asyncio.gather(*list(dispatcher._background_tasks))
    assert updated_cards and "已过期" in updated_cards[-1][1]["header"]["title"]["content"]
    assert _card_images(updated_cards[-1][1]) == []

    # 4. Toggle switches: task_enabled, douban_wish_auto_subscribe, douban_wish_sync_removals
    r_t_task = await dispatcher.handle_ws_event(
        "event", _cb("ev_dw_tog1", {"action": "douban_wish_toggle", "key": "task_enabled"})
    )
    assert r_t_task and r_t_task["toast"]["type"] == "success"
    session.expire_all()
    ts = await session.get(TaskState, "douban_wish_sync")
    assert ts is not None and ts.paused is False and ts.next_run_at is not None

    r_t_task_off = await dispatcher.handle_ws_event(
        "event", _cb("ev_dw_tog2", {"action": "douban_wish_toggle", "key": "task_enabled"})
    )
    assert r_t_task_off and r_t_task_off["toast"]["type"] == "success"
    session.expire_all()
    ts = await session.get(TaskState, "douban_wish_sync")
    assert ts is not None and ts.paused is True and ts.next_run_at is None

    await dispatcher.handle_ws_event(
        "event", _cb("ev_dw_tog3", {"action": "douban_wish_toggle", "key": "douban_wish_auto_subscribe"})
    )
    await dispatcher.handle_ws_event(
        "event", _cb("ev_dw_tog4", {"action": "douban_wish_toggle", "key": "douban_wish_sync_removals"})
    )
    session.expire_all()
    eff = await get_effective_settings(session)
    assert eff.douban_wish_auto_subscribe is False
    assert eff.douban_wish_sync_removals is False

    # 5. Switch target Emby user via select_static dropdown & back to auto
    r_u1 = await dispatcher.handle_ws_event(
        "event", _cb("ev_dw_u1", {"action": "douban_wish_set_emby_user"}, option="emby_u_guest")
    )
    assert r_u1 and "客厅电视" in _card_markdown_text(r_u1["card"]["data"])
    session.expire_all()
    assert (await get_effective_settings(session)).douban_wish_emby_user_id == "emby_u_guest"

    r_u2 = await dispatcher.handle_ws_event(
        "event", _cb("ev_dw_u2", {"action": "douban_wish_set_emby_user"}, option="__auto__")
    )
    assert r_u2 and "自动选择（首个管理员）" in _card_markdown_text(r_u2["card"]["data"])
    session.expire_all()
    assert (await get_effective_settings(session)).douban_wish_emby_user_id == ""

    # 6. Edit collection name & max_items form (invalid then valid)
    r_cfg_bad = await dispatcher.handle_ws_event(
        "event",
        _cb(
            "ev_dw_cfg_bad",
            {},
            name="douban_wish_config_submit",
            form_value={"collection_name": "我的豆瓣", "max_items": "5"},
        ),
    )
    assert r_cfg_bad and r_cfg_bad["toast"]["type"] == "error"

    r_cfg_ok = await dispatcher.handle_ws_event(
        "event",
        _cb(
            "ev_dw_cfg_ok",
            {},
            name="douban_wish_config_submit",
            form_value={"douban_user_id": "https://www.douban.com/people/98765432/", "collection_name": "我的豆瓣想看", "max_items": "300"},
        ),
    )
    assert r_cfg_ok and r_cfg_ok["toast"]["type"] == "success"
    session.expire_all()
    eff = await get_effective_settings(session)
    assert eff.douban_wish_collection_name == "我的豆瓣想看"
    assert eff.douban_wish_max_items == 300

    # 7. Seed playable media + DoubanWishItems (synced / pending_emby / unmatched) and verify test, sync, items & retry match
    mi = MediaItem(
        id="mi_dw_1",
        media_type=MediaType.movie,
        title="肖申克的救赎",
        year=1994,
        tmdb_id="278",
        status=ItemStatus.active,
    )
    mf = MediaFile(id="mf_dw_1", media_item_id="mi_dw_1", filename="Shawshank.mkv", status=ItemStatus.active)
    ms = MediaSource(
        id="ms_dw_1",
        media_file_id="mf_dw_1",
        share_url="https://pan.quark.cn/s/dw1",
        share_id="dw1",
        share_file_id="sf_dw_1",
        status=SourceStatus.available,
    )
    w_pending = DoubanWishItem(
        id="dw_item_1",
        douban_user_id="98765432",
        douban_id="1292052",
        title="肖申克的救赎",
        year=1994,
        douban_type="movie",
        status="active",
        tmdb_id="278",
        media_type=MediaType.movie,
        match_status="matched",
        media_item_id="mi_dw_1",
        in_emby_collection=False,
    )
    w_unmatched = DoubanWishItem(
        id="dw_item_2",
        douban_user_id="98765432",
        douban_id="3541415",
        title="盗梦空间",
        year=2010,
        douban_type="movie",
        status="active",
        match_status="unmatched",
        match_error="首次未命中",
    )
    session.add_all([mi, mf, ms, w_pending, w_unmatched])
    await session.commit()

    # Test connection
    r_test = await dispatcher.handle_ws_event("event", _cb("ev_dw_test", {"action": "douban_wish_test"}))
    assert r_test and r_test["toast"]["type"] == "success"
    test_md = _card_markdown_text(r_test["card"]["data"])
    assert "检测到 12 部 想看" in test_md and "王野" in test_md

    # Sync Emby collection only
    r_emby = await dispatcher.handle_ws_event("event", _cb("ev_dw_emby", {"action": "douban_wish_sync_emby"}))
    assert r_emby and r_emby["toast"]["type"] == "success"
    assert "我的豆瓣想看" in _card_markdown_text(r_emby["card"]["data"])
    session.expire_all()
    w1_after = await session.get(DoubanWishItem, "dw_item_1")
    assert w1_after is not None and w1_after.in_emby_collection is True

    # Trigger full sync now
    r_sync_now = await dispatcher.handle_ws_event("event", _cb("ev_dw_syncnow", {"action": "douban_wish_sync_now"}))
    assert r_sync_now and r_sync_now["toast"]["type"] == "success"
    session.expire_all()
    ts = await session.get(TaskState, "douban_wish_sync")
    assert ts is not None and ts.run_requested is True

    # List wish items filtered by unmatched -> shows retry match button -> retry matches via monkeypatch
    r_items = await dispatcher.handle_ws_event(
        "event",
        _cb("ev_dw_items_u", {"action": "nav_panel", "panel": "douban_wish_items", "page": 1}, option="unmatched"),
    )
    assert r_items and "盗梦空间" in _card_markdown_text(r_items["card"]["data"])
    assert "肖申克的救赎" not in _card_markdown_text(r_items["card"]["data"])
    item_btns = _card_buttons(r_items["card"]["data"])
    assert any(_button_action_value(b).get("action") == "douban_wish_retry_match" for b in item_btns)

    async def _fake_resolve_wish(_tmdb, _douban, _wish, *, cookie=""):
        return {"tmdb_id": "27205", "media_type": "movie"}, "movie", None

    async def _fake_bind(db, _settings, wish, *, tmdb_id, media_type, details):
        wish.tmdb_id = tmdb_id
        wish.media_type = media_type
        wish.match_status = "matched"
        wish.match_error = None
        await db.flush()
        return {"emby": None}

    monkeypatch.setattr("internal.feishu.bot._resolve_wish_to_tmdb", _fake_resolve_wish)
    monkeypatch.setattr("internal.feishu.bot.bind_douban_wish_tmdb", _fake_bind)
    monkeypatch.setattr("internal.feishu.bot.TMDBClient.configured", property(lambda self: True))
    async def _fake_tmdb_details(self, kind, tid):
        return {"id": tid, "title": "盗梦空间", "release_date": "2010-07-16"}
    monkeypatch.setattr("internal.feishu.bot.TMDBClient.details", _fake_tmdb_details)

    r_retry = await dispatcher.handle_ws_event(
        "event",
        _cb("ev_dw_retry", {"action": "douban_wish_retry_match", "wish_id": "dw_item_2", "page": 1, "status_filter": "all"}),
    )
    assert r_retry and r_retry["toast"]["type"] == "success"
    session.expire_all()
    w2_after = await session.get(DoubanWishItem, "dw_item_2")
    assert w2_after is not None and w2_after.match_status == "matched" and w2_after.tmdb_id == "27205"

    # 8. Clear Douban Cookie via confirm action
    r_clr = await dispatcher.handle_ws_event("event", _cb("ev_dw_clr", {"action": "douban_wish_clear_cookie"}))
    assert r_clr and r_clr["toast"]["type"] == "success"
    session.expire_all()
    assert (await get_effective_settings(session)).douban_cookie == ""


@pytest.mark.asyncio
async def test_playback_notify_blocks_prewarm_probe_mid_ranges_and_cross_channel_dups(session, monkeypatch):
    from internal.config.settings import get_settings
    from internal.emby import playback_monitor as pm
    from internal.playback import prewarm as prewarm_mod

    _TOKEN_CACHE.clear()
    pm._LOCAL_DEDUP.clear()
    pm._LOCAL_DEDUP_TTL.clear()
    prewarm_mod._suppress_scheduling.clear()
    prewarm_mod._probe_notify_suppress_until.clear()

    sent_cards: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-dedup", "expire": 7200})
        if "/open-apis/im/v1/messages" in request.url.path:
            sent_cards.append(json.loads(body["content"]))
            return httpx.Response(200, json={"code": 0, "data": {"message_id": f"om_dup_{len(sent_cards)}"}})
        return httpx.Response(404)

    await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu_app",
        feishu_app_id="cli_dup_test",
        feishu_app_secret="sec_dup_test_123",
        feishu_receive_id="ou_dup_user",
        notify_on_playback_start=True,
        playback_start_series_mode="every_episode",
    )
    show = MediaItem(id="mi_xlz", media_type=MediaType.tv, title="聊斋", year=2026, tmdb_id="77777")
    ep30 = MediaEpisode(id="ep_xlz_30", media_item_id="mi_xlz", season_number=1, episode_number=30)
    ep31 = MediaEpisode(id="ep_xlz_31", media_item_id="mi_xlz", season_number=1, episode_number=31)
    mf30 = MediaFile(
        id="mf_xlz_30",
        media_item_id="mi_xlz",
        episode_id="ep_xlz_30",
        filename="新聊斋.S01E30.mkv",
        logical_path="STRM/电视剧/中国/新聊斋 (2026)/Season 1/新聊斋.2026.S01E30.strm",
        resolution="4K",
        hdr_type="HDR",
        codec="HEVC",
        status=ItemStatus.active,
    )
    mf31 = MediaFile(
        id="mf_xlz_31",
        media_item_id="mi_xlz",
        episode_id="ep_xlz_31",
        filename="新聊斋.S01E31.mkv",
        logical_path="STRM/电视剧/中国/新聊斋 (2026)/Season 1/新聊斋.2026.S01E31.strm",
        resolution="4K",
        hdr_type="HDR",
        codec="HEVC",
        status=ItemStatus.active,
    )
    movie = MediaItem(id="mi_mv_dup", media_type=MediaType.movie, title="沙丘2", year=2024, tmdb_id="88888")
    mf_mv = MediaFile(
        id="mf_mv_dup",
        media_item_id="mi_mv_dup",
        filename="Dune.Part.Two.2024.mkv",
        resolution="4K",
        codec="HEVC",
        status=ItemStatus.active,
    )
    session.add_all([show, ep30, ep31, mf30, mf31, movie, mf_mv])
    await session.commit()

    class _FakeEmbyMulti:
        enabled = True

        def __init__(self) -> None:
            self.sessions: list[dict] = []
            self.activities: list[dict] = []

        async def list_sessions(self) -> list[dict]:
            return list(self.sessions)

        async def list_activity_log(self, *, limit: int = 20) -> list[dict]:
            return list(self.activities)

    fake_emby = _FakeEmbyMulti()
    fake_emby.sessions = [
        {
            "Id": "sess_atv_1",
            "UserName": "admin",
            "Client": "SenPlayer",
            "DeviceName": "Apple TV",
            "NowPlayingItem": {
                "Id": "emby_ep_30",
                "Type": "Episode",
                "SeriesName": "新聊斋",
                "Name": "飞相相公 (三)",
                "ProductionYear": 2026,
                "ParentIndexNumber": 1,
                "IndexNumber": 30,
                "Path": "/media/STRM/电视剧/中国/新聊斋 (2026)/Season 1/新聊斋.2026.S01E30.strm",
                "MediaStreams": [
                    {"Type": "Video", "Width": 3840, "Height": 2160, "Codec": "hevc", "VideoRangeType": "HDR"}
                ],
            },
        }
    ]
    fake_emby.activities = [{"Id": 500, "Type": "playback.stop", "Name": "old", "ItemId": "1"}]

    transport = httpx.MockTransport(handler)
    settings = get_settings()
    monitor = pm.PlaybackSessionMonitor(repeat_cooldown_seconds=3600)
    # Seed baseline BEFORE playback starts
    empty_emby = _FakeEmbyMulti()
    empty_emby.activities = list(fake_emby.activities)
    assert await monitor.poll_once(session, settings, emby_client=empty_emby, notify_transport=transport, now_mono=100.0) == 0

    # 1. Real playback of S01E30 starts (DB title "聊斋" vs Emby SeriesName "新聊斋") -> 1 card sent.
    ok_ep30 = await pm.notify_playback_started_from_stream(
        "mf_xlz_30",
        user_agent="SenPlayer/1.0",
        client_ip="192.168.1.20",
        range_header="bytes=0-1048575",
        settle_delay=0,
        emby_client=fake_emby,
        notify_transport=transport,
        now_mono=110.0,
    )
    assert ok_ep30 is True
    assert len(sent_cards) == 1
    assert "S01E30" in sent_cards[0]["header"]["title"]["content"]

    # 2. Worker polls /Sessions + ActivityLog for the same S01E30 -> deduplicated via shared Emby item & title keys!
    fake_emby.activities.insert(
        0,
        {
            "Id": 501,
            "Type": "playback.start",
            "Name": "admin 在 Apple TV 上开始播放 新聊斋 - S1, Ep30 - 飞相相公 (三)",
            "ItemId": "emby_ep_30",
        },
    )
    assert await monitor.poll_once(session, settings, emby_client=fake_emby, notify_transport=transport, now_mono=115.0) == 0
    assert len(sent_cards) == 1

    # 3. 15s later: next-episode prewarm probes S01E31 with Lavf UA while S01E30 is still playing.
    # Even WITHOUT prewarm suppression flag, episode mismatch must prevent S01E30 session hijacking!
    ok_ep31_probe = await pm.notify_playback_started_from_stream(
        "mf_xlz_31",
        user_agent="Lavf/61.7.100",
        client_ip="172.30.253.1",
        range_header="bytes=0-8388607",
        settle_delay=0,
        emby_client=fake_emby,
        notify_transport=transport,
        now_mono=125.0,
    )
    assert ok_ep31_probe is False
    assert len(sent_cards) == 1

    # Also verify prewarm suppression explicitly blocks active prewarm requests (even non-Lavf).
    prewarm_mod._suppress_scheduling.add("mf_xlz_31")
    try:
        assert (
            await pm.notify_playback_started_from_stream(
                "mf_xlz_31",
                user_agent="SenPlayer/1.0",
                client_ip="192.168.1.20",
                settle_delay=0,
                emby_client=fake_emby,
                notify_transport=transport,
                now_mono=126.0,
            )
            is False
        )
    finally:
        prewarm_mod._suppress_scheduling.discard("mf_xlz_31")
    assert len(sent_cards) == 1

    # 3b. SenPlayer pre-buffers next episode S01E31 while Emby is still playing S01E30 tail ->
    # must defer cleanly to PlaybackSessionMonitor (neither duplicate S01E30 nor premature fallback).
    ok_ep31_prebuffer = await pm.notify_playback_started_from_stream(
        "mf_xlz_31",
        user_agent="SenPlayer/1.0",
        client_ip="192.168.1.20",
        range_header="bytes=0-1048575",
        settle_delay=0,
        emby_client=fake_emby,
        notify_transport=transport,
        now_mono=127.0,
    )
    assert ok_ep31_prebuffer is False
    assert len(sent_cards) == 1

    # 4. Mid-file proxy chunk / seek Range request (>0) after cooldown must NOT trigger a fake "started playing".
    ok_mid_range = await pm.notify_playback_started_from_stream(
        "mf_xlz_30",
        user_agent="SenPlayer/1.0",
        client_ip="192.168.1.20",
        range_header="bytes=268435456-",
        settle_delay=0,
        emby_client=fake_emby,
        notify_transport=transport,
        now_mono=5000.0,
    )
    assert ok_mid_range is False
    assert len(sent_cards) == 1

    # 5. User genuinely switches to S01E31 (not poisoned by step 3!) -> sends 1 card for S01E31.
    fake_emby.sessions[0]["NowPlayingItem"] = {
        "Id": "emby_ep_31",
        "Type": "Episode",
        "SeriesName": "新聊斋",
        "Name": "龙飞相公 (四)",
        "ProductionYear": 2026,
        "ParentIndexNumber": 1,
        "IndexNumber": 31,
        "Path": "/media/STRM/电视剧/中国/新聊斋 (2026)/Season 1/新聊斋.2026.S01E31.strm",
    }
    ok_ep31_real = await pm.notify_playback_started_from_stream(
        "mf_xlz_31",
        user_agent="SenPlayer/1.0",
        client_ip="192.168.1.20",
        range_header="bytes=0-1048575",
        settle_delay=0,
        emby_client=fake_emby,
        notify_transport=transport,
        now_mono=180.0,
    )
    assert ok_ep31_real is True
    assert len(sent_cards) == 2
    assert "S01E31" in sent_cards[1]["header"]["title"]["content"]

    # 6. Cross-channel fallback ("直连观众") vs real Emby user ("admin") within 60s -> only 1 notification!
    # Also simulate two independent processes sharing Redis via FakeRedis.
    class _FakeRedis:
        def __init__(self) -> None:
            self.store: dict[str, str] = {}

        async def exists(self, key: str) -> int:
            return 1 if key in self.store else 0

        async def set(self, key: str, value: str, *, ex: int | None = None, nx: bool = False):
            if nx and key in self.store:
                return False
            self.store[key] = value
            return True

        async def delete(self, key: str) -> int:
            return 1 if self.store.pop(key, None) is not None else 0

    fake_redis = _FakeRedis()

    async def _fake_get_redis():
        return fake_redis

    monkeypatch.setattr(pm, "get_redis_client", _fake_get_redis)

    # sw-api sees movie play before Emby reports session -> falls back to "直连观众"
    no_sess_emby = _FakeEmbyMulti()
    ok_fallback = await pm.notify_playback_started_from_stream(
        "mf_mv_dup",
        user_agent="Infuse/7.7",
        client_ip="192.168.1.50",
        settle_delay=0,
        emby_client=no_sess_emby,
        notify_transport=transport,
        now_mono=300.0,
    )
    assert ok_fallback is True
    assert len(sent_cards) == 3

    # Clear process-local cache to simulate separate sw-worker container sharing only Redis.
    pm._LOCAL_DEDUP.clear()
    pm._LOCAL_DEDUP_TTL.clear()

    # 4s later, sw-worker sees admin playing the same movie on Apple TV -> suppressed by Redis title_fallback!
    movie_emby = _FakeEmbyMulti()
    movie_emby.sessions = [
        {
            "Id": "sess_mv_admin",
            "UserName": "admin",
            "Client": "Infuse",
            "DeviceName": "Apple TV",
            "NowPlayingItem": {
                "Id": "emby_mv_1",
                "Type": "Movie",
                "Name": "沙丘2",
                "ProductionYear": 2024,
            },
        }
    ]
    assert await monitor.poll_once(session, settings, emby_client=movie_emby, notify_transport=transport, now_mono=304.0) == 0
    assert len(sent_cards) == 3

    # 7. Distinct real users (admin vs guest) watching the same movie do NOT block each other via title_recent.
    pm._LOCAL_DEDUP.clear()
    pm._LOCAL_DEDUP_TTL.clear()
    fake_redis.store.clear()
    dual_emby = _FakeEmbyMulti()
    dual_emby.sessions = [
        {
            "Id": "sess_u1",
            "UserName": "admin",
            "Client": "Infuse",
            "DeviceName": "Apple TV",
            "NowPlayingItem": {"Id": "emby_mv_9", "Type": "Movie", "Name": "沙丘2", "ProductionYear": 2024},
        }
    ]
    assert await monitor.poll_once(session, settings, emby_client=dual_emby, notify_transport=transport, now_mono=400.0) == 1
    assert len(sent_cards) == 4
    dual_emby.sessions.append(
        {
            "Id": "sess_u2",
            "UserName": "guest",
            "Client": "SenPlayer",
            "DeviceName": "iPhone",
            "NowPlayingItem": {"Id": "emby_mv_9", "Type": "Movie", "Name": "沙丘2", "ProductionYear": 2024},
        }
    )
    assert await monitor.poll_once(session, settings, emby_client=dual_emby, notify_transport=transport, now_mono=410.0) == 1
    assert len(sent_cards) == 5

    # 8. Continuous playback heartbeat keeps dedup alive across long movies (>cooldown) without re-notifying.
    short_monitor = pm.PlaybackSessionMonitor(repeat_cooldown_seconds=120)
    assert await short_monitor.poll_once(session, settings, emby_client=dual_emby, notify_transport=transport, now_mono=600.0) == 0
    # Poll at +70s refreshes active TTL; poll at +130s (past original 120s cooldown) still silent.
    assert await short_monitor.poll_once(session, settings, emby_client=dual_emby, notify_transport=transport, now_mono=670.0) == 0
    # Simulate brief Emby session drop then resume at +135s -> refreshed dedup still suppresses duplicate!
    empty_s = _FakeEmbyMulti()
    assert await short_monitor.poll_once(session, settings, emby_client=empty_s, notify_transport=transport, now_mono=730.0) == 0
    assert await short_monitor.poll_once(session, settings, emby_client=dual_emby, notify_transport=transport, now_mono=735.0) == 0
    assert len(sent_cards) == 5


@pytest.mark.asyncio
async def test_playback_start_series_once_and_cooldown_modes(session, monkeypatch):
    from internal.config.settings import get_settings
    from internal.emby import playback_monitor as pm
    from internal.incidents import notification_config

    _TOKEN_CACHE.clear()
    pm._LOCAL_DEDUP.clear()
    pm._LOCAL_DEDUP_TTL.clear()
    pm._EMBY_ITEM_TO_MF.clear()
    pm._MF_ACTIVE_SERIES.clear()

    sent_cards: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-series", "expire": 7200})
        if "/open-apis/im/v1/messages" in request.url.path:
            sent_cards.append(json.loads(body["content"]))
            return httpx.Response(200, json={"code": 0, "data": {"message_id": f"om_ser_{len(sent_cards)}"}})
        return httpx.Response(404)

    # 1. Defaults: series_once + 0s (no cooldown), and invalid values are rejected.
    cfg = await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu_app",
        feishu_app_id="cli_ser_test",
        feishu_app_secret="sec_ser_test_123",
        feishu_receive_id="ou_ser_user",
        notify_on_playback_start=True,
    )
    await session.commit()
    assert cfg["playback_start_series_mode"] == "series_once"
    assert cfg["playback_start_series_cooldown_seconds"] == 0
    loaded = await notification_config(session)
    assert loaded["playback_start_series_mode"] == "series_once"
    assert loaded["playback_start_series_cooldown_seconds"] == 0

    with pytest.raises(ValueError):
        await save_notification_config(
            session,
            enabled=True,
            playback_start_series_mode="invalid_mode",
        )
    with pytest.raises(ValueError):
        await save_notification_config(
            session,
            enabled=True,
            playback_start_series_cooldown_seconds=1800,
        )

    show = MediaItem(id="mi_ser_1", media_type=MediaType.tv, title="聊斋", year=2026, tmdb_id="71001")
    ep1 = MediaEpisode(id="ep_ser_1", media_item_id="mi_ser_1", season_number=1, episode_number=1)
    ep2 = MediaEpisode(id="ep_ser_2", media_item_id="mi_ser_1", season_number=1, episode_number=2)
    ep3 = MediaEpisode(id="ep_ser_3", media_item_id="mi_ser_1", season_number=1, episode_number=3)
    mf1 = MediaFile(
        id="mf_ser_1",
        media_item_id="mi_ser_1",
        episode_id="ep_ser_1",
        filename="新聊斋.S01E01.mkv",
        logical_path="STRM/电视剧/中国/新聊斋 (2026)/Season 1/新聊斋.2026.S01E01.strm",
        resolution="4K",
        codec="HEVC",
        status=ItemStatus.active,
    )
    mf2 = MediaFile(
        id="mf_ser_2",
        media_item_id="mi_ser_1",
        episode_id="ep_ser_2",
        filename="新聊斋.S01E02.mkv",
        logical_path="STRM/电视剧/中国/新聊斋 (2026)/Season 1/新聊斋.2026.S01E02.strm",
        resolution="4K",
        codec="HEVC",
        status=ItemStatus.active,
    )
    mf3 = MediaFile(
        id="mf_ser_3",
        media_item_id="mi_ser_1",
        episode_id="ep_ser_3",
        filename="新聊斋.S01E03.mkv",
        logical_path="STRM/电视剧/中国/新聊斋 (2026)/Season 1/新聊斋.2026.S01E03.strm",
        resolution="4K",
        codec="HEVC",
        status=ItemStatus.active,
    )
    session.add_all([show, ep1, ep2, ep3, mf1, mf2, mf3])
    await session.commit()

    class _FakeClockRedis:
        def __init__(self) -> None:
            self.now = 100.0
            self.store: dict[str, tuple[str, float]] = {}

        def _prune(self, key: str) -> None:
            entry = self.store.get(key)
            if entry is not None and self.now >= entry[1]:
                self.store.pop(key, None)

        async def exists(self, key: str) -> int:
            self._prune(key)
            return 1 if key in self.store else 0

        async def get(self, key: str) -> str | None:
            self._prune(key)
            entry = self.store.get(key)
            return entry[0] if entry is not None else None

        async def set(self, key: str, value: str, *, ex: int | None = None, nx: bool = False):
            self._prune(key)
            if nx and key in self.store:
                return False
            exp = self.now + float(ex if ex is not None else 3600)
            self.store[key] = (value, exp)
            return True

        async def expire(self, key: str, ex: int) -> int:
            self._prune(key)
            entry = self.store.get(key)
            if entry is None:
                return 0
            self.store[key] = (entry[0], self.now + float(ex))
            return 1

        async def delete(self, key: str) -> int:
            return 1 if self.store.pop(key, None) is not None else 0

    fake_redis = _FakeClockRedis()

    async def _fake_get_redis():
        return fake_redis

    monkeypatch.setattr(pm, "get_redis_client", _fake_get_redis)

    class _FakeEmby:
        enabled = True

        def __init__(self) -> None:
            self.sessions: list[dict] = []
            self.activities: list[dict] = []

        async def list_sessions(self) -> list[dict]:
            return list(self.sessions)

        async def list_activity_log(self, *, limit: int = 20) -> list[dict]:
            return list(self.activities)

    def _ep_sess(sess_id: str, user: str, ep_num: int, *, series: str = "新聊斋", series_id: str = "ser_100") -> dict:
        return {
            "Id": sess_id,
            "UserName": user,
            "Client": "SenPlayer",
            "DeviceName": "Apple TV",
            "NowPlayingItem": {
                "Id": f"emby_{series_id}_e{ep_num}",
                "Type": "Episode",
                "SeriesId": series_id,
                "SeriesName": series,
                "Name": f"第 {ep_num} 集剧情",
                "ProductionYear": 2026,
                "ParentIndexNumber": 1,
                "IndexNumber": ep_num,
                "Path": f"/media/STRM/电视剧/中国/{series} (2026)/Season 1/{series}.2026.S01E{ep_num:02d}.strm",
            },
        }

    transport = httpx.MockTransport(handler)
    settings = get_settings()
    emby = _FakeEmby()
    monitor = pm.PlaybackSessionMonitor(repeat_cooldown_seconds=3600)

    # Seed empty baseline at t=100
    fake_redis.now = 100.0
    assert await monitor.poll_once(session, settings, emby_client=emby, notify_transport=transport, now_mono=100.0) == 0

    # 2. Zero-cooldown binge-watching: S01E01 sends 1 notification via stream fast-path.
    fake_redis.now = 110.0
    emby.sessions = [_ep_sess("sess_atv", "admin", 1)]
    assert await pm.notify_playback_started_from_stream(
        "mf_ser_1",
        user_agent="SenPlayer/1.0",
        client_ip="192.168.1.20",
        range_header="bytes=0-1048575",
        settle_delay=0,
        emby_client=emby,
        notify_transport=transport,
        now_mono=110.0,
    ) is True
    assert len(sent_cards) == 1
    assert "S01E01" in sent_cards[0]["header"]["title"]["content"]

    # Monitor polls continuously across 30 minutes (keeping 90s series lease alive).
    for t in range(120, 1920, 30):
        fake_redis.now = float(t)
        assert await monitor.poll_once(session, settings, emby_client=emby, notify_transport=transport, now_mono=float(t)) == 0

    # Seamlessly switch to S01E02 at t=1930 -> suppressed!
    fake_redis.now = 1930.0
    emby.sessions = [_ep_sess("sess_atv", "admin", 2)]
    assert await monitor.poll_once(session, settings, emby_client=emby, notify_transport=transport, now_mono=1930.0) == 0
    assert await pm.notify_playback_started_from_stream(
        "mf_ser_2",
        user_agent="SenPlayer/1.0",
        client_ip="192.168.1.20",
        range_header="bytes=0-1048575",
        settle_delay=0,
        emby_client=emby,
        notify_transport=transport,
        now_mono=1932.0,
    ) is False
    assert len(sent_cards) == 1

    # Brief 30s stop between episodes (<90s grace) then S01E03 -> still treated as continuous binge, suppressed!
    fake_redis.now = 1960.0
    emby.sessions = []
    assert await monitor.poll_once(session, settings, emby_client=emby, notify_transport=transport, now_mono=1960.0) == 0
    fake_redis.now = 1990.0
    emby.sessions = [_ep_sess("sess_atv", "admin", 3)]
    assert await monitor.poll_once(session, settings, emby_client=emby, notify_transport=transport, now_mono=1990.0) == 0
    assert len(sent_cards) == 1

    # Distinct real user (alice) watching same series -> notifies normally!
    fake_redis.now = 2000.0
    emby.sessions = [_ep_sess("sess_atv", "admin", 3), _ep_sess("sess_alice", "alice", 1)]
    assert await monitor.poll_once(session, settings, emby_client=emby, notify_transport=transport, now_mono=2000.0) == 1
    assert len(sent_cards) == 2

    # Admin switches to a different show -> notifies immediately!
    fake_redis.now = 2010.0
    emby.sessions = [_ep_sess("sess_atv", "admin", 1, series="庆余年", series_id="ser_200")]
    assert await monitor.poll_once(session, settings, emby_client=emby, notify_transport=transport, now_mono=2010.0) == 1
    assert len(sent_cards) == 3

    # Return admin to 新聊斋 S01E03 then stop watching completely for >90s -> re-watching same episode S01E03 notifies!
    fake_redis.now = 2020.0
    emby.sessions = [_ep_sess("sess_atv", "admin", 3)]
    assert await monitor.poll_once(session, settings, emby_client=emby, notify_transport=transport, now_mono=2020.0) == 0
    fake_redis.now = 2030.0
    emby.sessions = []
    assert await monitor.poll_once(session, settings, emby_client=emby, notify_transport=transport, now_mono=2030.0) == 0
    # After 95s idle (>= 90s grace), monitor releases stopped session dedup & series keys.
    fake_redis.now = 2125.0
    assert await monitor.poll_once(session, settings, emby_client=emby, notify_transport=transport, now_mono=2125.0) == 0
    # User comes back and resumes S01E03 (even via sw-api stream path!) -> notifies again!
    fake_redis.now = 2145.0
    emby.sessions = [_ep_sess("sess_atv", "admin", 3)]
    assert await pm.notify_playback_started_from_stream(
        "mf_ser_3",
        user_agent="SenPlayer/1.0",
        client_ip="192.168.1.20",
        range_header="bytes=0-1048575",
        settle_delay=0,
        emby_client=emby,
        notify_transport=transport,
        now_mono=2145.0,
    ) is True
    assert len(sent_cards) == 4
    assert "S01E03" in sent_cards[3]["header"]["title"]["content"]

    # 3. 2-hour cooldown mode (7200s): stopping and resuming within 2h stays silent; after 2h notifies again.
    await save_notification_config(
        session,
        enabled=True,
        notify_on_playback_start=True,
        playback_start_series_mode="series_once",
        playback_start_series_cooldown_seconds=7200,
    )
    await session.commit()
    pm._LOCAL_DEDUP.clear()
    pm._LOCAL_DEDUP_TTL.clear()
    fake_redis.store.clear()
    monitor2 = pm.PlaybackSessionMonitor(repeat_cooldown_seconds=3600)
    emby.sessions = []
    fake_redis.now = 5000.0
    assert await monitor2.poll_once(session, settings, emby_client=emby, notify_transport=transport, now_mono=5000.0) == 0

    fake_redis.now = 5010.0
    emby.sessions = [_ep_sess("sess_atv", "admin", 1)]
    assert await monitor2.poll_once(session, settings, emby_client=emby, notify_transport=transport, now_mono=5010.0) == 1
    assert len(sent_cards) == 5

    # Stop at t=5020, resume S01E02 at +1h (t=8620 < 5010 + 7200) -> still in 2h cooldown, suppressed!
    fake_redis.now = 5020.0
    emby.sessions = []
    assert await monitor2.poll_once(session, settings, emby_client=emby, notify_transport=transport, now_mono=5020.0) == 0
    fake_redis.now = 8620.0
    emby.sessions = [_ep_sess("sess_atv", "admin", 2)]
    assert await monitor2.poll_once(session, settings, emby_client=emby, notify_transport=transport, now_mono=8620.0) == 0
    assert len(sent_cards) == 5

    # Stop again at t=8630 (series lease refreshed at 8620 for +7200 -> expires at 15820).
    # Resume S01E03 at t=15900 (> 15820) -> cooldown expired, notifies!
    fake_redis.now = 8630.0
    emby.sessions = []
    assert await monitor2.poll_once(session, settings, emby_client=emby, notify_transport=transport, now_mono=8630.0) == 0
    fake_redis.now = 15900.0
    emby.sessions = [_ep_sess("sess_atv", "admin", 3)]
    assert await monitor2.poll_once(session, settings, emby_client=emby, notify_transport=transport, now_mono=15900.0) == 1
    assert len(sent_cards) == 6
    assert "S01E03" in sent_cards[5]["header"]["title"]["content"]

    # 4. Stream-only client (e.g. iPhone SenPlayer with NowPlayingItem=None) in zero-cooldown mode:
    # mid-file Range touches keep the series alive past the initial 360s TTL; stopping past 360s resets it.
    await save_notification_config(
        session,
        enabled=True,
        notify_on_playback_start=True,
        playback_start_series_mode="series_once",
        playback_start_series_cooldown_seconds=0,
    )
    await session.commit()
    pm._LOCAL_DEDUP.clear()
    pm._LOCAL_DEDUP_TTL.clear()
    pm._MF_ACTIVE_SERIES.clear()
    fake_redis.store.clear()

    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    iphone_emby = _FakeEmby()
    iphone_emby.sessions = [
        {
            "Id": "sess_iphone_1",
            "UserName": "admin",
            "Client": "SenPlayer",
            "DeviceName": "iPhone",
            "LastActivityDate": now_iso,
            "NowPlayingItem": None,
        }
    ]
    fake_redis.now = 20000.0
    assert await pm.notify_playback_started_from_stream(
        "mf_ser_1",
        user_agent="Lavf/60.16.100",
        client_ip="172.30.253.1",
        range_header="bytes=0-1048575",
        settle_delay=0,
        emby_client=iphone_emby,
        notify_transport=transport,
        now_mono=20000.0,
    ) is True
    assert len(sent_cards) == 7

    # Mid-file Range keepalives at +200s and +400s keep series alive past initial 360s TTL.
    fake_redis.now = 20200.0
    assert await pm.touch_stream_playback_activity("mf_ser_1", now_mono=20200.0) is True
    fake_redis.now = 20400.0
    assert await pm.touch_stream_playback_activity("mf_ser_1", now_mono=20400.0) is True

    # Auto-advance to S01E02 at +500s -> still continuous binge, suppressed!
    fake_redis.now = 20500.0
    assert await pm.notify_playback_started_from_stream(
        "mf_ser_2",
        user_agent="Lavf/60.16.100",
        client_ip="172.30.253.1",
        range_header="bytes=0-1048575",
        settle_delay=0,
        emby_client=iphone_emby,
        notify_transport=transport,
        now_mono=20500.0,
    ) is False
    assert len(sent_cards) == 7

    # User exits iPhone player; >360s later (t=20900) opens S01E03 -> notifies again!
    fake_redis.now = 20900.0
    assert await pm.notify_playback_started_from_stream(
        "mf_ser_3",
        user_agent="Lavf/60.16.100",
        client_ip="172.30.253.1",
        range_header="bytes=0-1048575",
        settle_delay=0,
        emby_client=iphone_emby,
        notify_transport=transport,
        now_mono=20900.0,
    ) is True
    assert len(sent_cards) == 8
    assert "S01E03" in sent_cards[7]["header"]["title"]["content"]


@pytest.mark.asyncio
async def test_catalog_failure_notification_switch_defaults_off_and_is_isolated_from_system_error(session):
    """catalog_failure notifications default to OFF without suppressing critical system errors."""
    from internal.incidents import is_notification_kind_enabled, record_incident

    sent_cards: list[dict] = []

    def feishu_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/auth/v3/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-cat-flag", "expire": 7200})
        if request.url.path.endswith("/im/v1/messages"):
            body = json.loads(request.content.decode("utf-8"))
            sent_cards.append(json.loads(body["content"]))
            return httpx.Response(200, json={"code": 0, "data": {"message_id": f"om_cf_{len(sent_cards)}"}})
        raise AssertionError(f"unexpected request {request.url}")

    transport = httpx.MockTransport(feishu_handler)

    cfg = await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu_app",
        feishu_app_id="cli_sw_cf",
        feishu_app_secret="sec_sw_cf",
        feishu_receive_id="ou_sw_admin",
        notify_on_system_error=True,
    )
    await session.commit()

    assert cfg["notify_on_catalog_failure"] is False
    assert is_notification_kind_enabled(cfg, "catalog_failure") is False
    assert is_notification_kind_enabled(cfg, "quark_auth") is True
    assert is_notification_kind_enabled(cfg, "douban_auth_failed") is True
    assert is_notification_kind_enabled(cfg, "task_failure") is True

    inc_cat = await record_incident(
        session,
        kind="catalog_failure",
        dedup_key="catalog_failure:cf_muted_1",
        title="自动补源已停止：测试剧",
        message="连续失败达到上限，已停止自动搜索",
        fingerprint="cf_muted_1:stopped",
    )
    inc_sys = await record_incident(
        session,
        kind="quark_auth",
        dedup_key="quark:cf_iso_test",
        title="夸克账号凭据可能已过期",
        message="请重新扫码登录",
        fingerprint="quark-cf-iso",
    )
    await session.commit()

    assert inc_cat.notification_status == "disabled"
    assert inc_sys.notification_status == "pending"

    res = await deliver_notifications(session, transport=transport)
    await session.commit()
    assert res["sent"] == 1
    assert len(sent_cards) == 1
    assert "夸克账号凭据" in sent_cards[0]["header"]["title"]["content"]

    # Opting in restores delivery for catalog_failure incidents.
    cfg_on = await save_notification_config(
        session,
        enabled=True,
        notify_on_catalog_failure=True,
    )
    await session.commit()
    assert cfg_on["notify_on_catalog_failure"] is True
    assert is_notification_kind_enabled(cfg_on, "catalog_failure") is True

    inc_cat_on = await record_incident(
        session,
        kind="catalog_failure",
        dedup_key="catalog_failure:cf_enabled_1",
        title="自动补源已停止：已开启测试剧",
        message="连续失败达到上限，已停止自动搜索",
        fingerprint="cf_enabled_1:stopped",
    )
    await session.commit()
    assert inc_cat_on.notification_status == "pending"

    res2 = await deliver_notifications(session, transport=transport)
    await session.commit()
    assert res2["sent"] == 1
    assert len(sent_cards) == 2
    assert "自动补源已停止：已开启测试剧" in sent_cards[1]["header"]["title"]["content"]












