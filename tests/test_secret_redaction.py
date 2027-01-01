"""Synthetic credentials must not reach logs or persisted diagnostics."""

import io
import json
import logging
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from uvicorn.logging import AccessFormatter

from internal.common.logging import REDACTED, RedactingFilter, redact_text, safe_dict, setup_logging
from internal.db.models import PlaybackLog, PlaybackStatus, SystemEvent
from internal.monitoring import add_event, update_task_progress
from internal.playback.resolver import PlaybackResolver
from internal.failures.registry import FailureRegistry


@pytest.mark.parametrize(
    ("raw", "secrets"),
    [
        ("Cookie: sid=synthetic-first; session=synthetic-second\r\n"
         " continuation=synthetic-third\r\nStatus: 502",
         ["synthetic-first", "synthetic-second", "synthetic-third"]),
        ("Set-Cookie: sid=synthetic-first; Path=/\nAuthorization: Basic synthetic-basic",
         ["synthetic-first", "synthetic-basic"]),
        ('{"password": "synthetic password with spaces", '
         '"headers": {"Cookie": "a=synthetic-first; b=synthetic-second"}}',
         ["synthetic password with spaces", "synthetic-first", "synthetic-second"]),
        ("GET https://example.invalid/play?token=synthetic-token&stoken=synthetic-share"
         "&sign=synthetic-sign&X-Emby-Token=synthetic-emby&quality=1080",
         ["synthetic-token", "synthetic-share", "synthetic-sign", "synthetic-emby"]),
        ("postgresql://account:synthetic-db@localhost/database", ["synthetic-db"]),
    ],
)
def test_text_redaction_covers_headers_quoted_values_and_urls(raw, secrets):
    result = redact_text(raw)
    assert REDACTED in result
    assert all(secret not in result for secret in secrets)
    assert redact_text(result) == result


def test_nested_redaction_preserves_data_and_does_not_mutate_input():
    original = {
        "response": [{"headers": {"X-Emby-Token": "synthetic-emby"}, "count": 3}],
        "auth": {"Authorization": "Bearer synthetic-bearer"},
        "tuple": ({"api-key": "synthetic-api"}, None),
        "url": "https://example.invalid/?access_token=synthetic-access&count=2",
        "custom": {"private_field": "synthetic-custom"},
    }
    result = safe_dict(original, {"private_field"})
    assert "synthetic-" not in json.dumps(result)
    assert result["response"][0]["count"] == 3
    assert result["url"].endswith("&count=2")
    assert isinstance(result["tuple"], tuple)
    assert original["response"][0]["headers"]["X-Emby-Token"] == "synthetic-emby"


@pytest.mark.parametrize(
    ("message", "args"),
    [
        ("password=%s count=%d", ("synthetic-password", 2)),
        ("password=%(password)s count=%(count)d", {"password": "synthetic-password", "count": 2}),
        ("payload=%s count=%d", ({"nested": [{"token": "synthetic-token"}]}, 2)),
    ],
)
def test_log_arguments_are_redacted_after_interpolation(message, args):
    record = logging.LogRecord("test.redaction", logging.ERROR, __file__, 101, message,
                               args if isinstance(args, tuple) else (args,), None)
    created = record.created
    RedactingFilter().filter(record)
    output = logging.Formatter("%(levelname)s %(name)s %(message)s").format(record)
    assert "synthetic-" not in output
    assert "count=2" in output
    assert output.startswith("ERROR test.redaction ")
    assert record.lineno == 101 and record.created == created


def test_exception_chain_stack_and_extra_fields_are_redacted():
    try:
        try:
            raise ValueError("Cookie: sid=synthetic-cookie; second=synthetic-second")
        except ValueError as cause:
            raise RuntimeError("GET https://example.invalid/?token=synthetic-token") from cause
    except RuntimeError:
        record = logging.LogRecord("test.redaction", logging.ERROR, __file__, 1,
                                   "request failed", (), sys.exc_info())
    record.stack_info = "stack metadata password=synthetic-stack"
    record.headers = {"nested": {"api_key": "synthetic-api"}}
    record.authorization = "Bearer synthetic-extra"
    RedactingFilter().filter(record)
    output = logging.Formatter("%(message)s %(headers)s %(authorization)s").format(record)
    assert "synthetic-" not in output
    assert "Traceback" in output and "RuntimeError" in output and "ValueError" in output
    assert "request failed" in output
    assert "stack metadata" in output


def test_uvicorn_access_formatter_and_nonpropagating_handler_are_supported(monkeypatch):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(AccessFormatter(
        '%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
        use_colors=False,
    ))
    access = logging.getLogger("uvicorn.access")
    monkeypatch.setattr(access, "handlers", [handler])
    monkeypatch.setattr(access, "propagate", False)
    monkeypatch.setattr(access, "level", logging.INFO)
    monkeypatch.setattr(logging.root, "handlers", [])
    monkeypatch.setattr(logging.root, "level", logging.root.level)
    for name in ("httpx", "httpcore"):
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "level", logger.level)
    setup_logging()
    setup_logging()
    assert sum(isinstance(item, RedactingFilter) for item in handler.filters) == 1
    access.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:1234", "GET",
                "/play?token=synthetic-access&quality=1080", "1.1", 200)
    output = stream.getvalue()
    assert "synthetic-access" not in output
    assert "GET /play?token=" in output
    assert "quality=1080 HTTP/1.1" in output and "200 OK" in output


@pytest.mark.asyncio
async def test_persisted_events_playback_and_task_errors_are_redacted(session):
    await add_event(session, level="error", module="test", event_type="test.failure",
                    message="password=synthetic-password",
                    detail={"headers": {"Cookie": "sid=synthetic-cookie; other=synthetic-other"},
                            "count": 2})
    await add_event(session, level="warning", module="test", event_type="test.text",
                    message="safe message", detail="token=synthetic-text")
    resolver = PlaybackResolver(session)
    await resolver._log("synthetic-media-id", None, PlaybackStatus.failed, "127.0.0.1",
                        "https://example.invalid/?sign=synthetic-sign")
    state = await update_task_progress(session, "catalog_metadata",
                                       phase="token=synthetic-phase",
                                       last_error="Authorization: Bearer synthetic-error")
    await session.commit()
    session.expire_all()
    events = (await session.execute(select(SystemEvent))).scalars().all()
    assert len(events) == 3
    for event in events:
        assert "synthetic-password" not in event.message
        assert "synthetic-sign" not in event.message
        assert "synthetic-cookie" not in (event.detail or "")
        assert "synthetic-other" not in (event.detail or "")
        assert "synthetic-text" not in (event.detail or "")
    structured = next(event for event in events if event.event_type == "test.failure")
    assert json.loads(structured.detail)["count"] == 2
    playback = (await session.execute(select(PlaybackLog))).scalar_one()
    assert "synthetic-sign" not in playback.message
    await session.refresh(state)
    assert "synthetic-phase" not in state.phase
    assert "synthetic-error" not in state.last_error


def test_failure_markers_redact_nested_details_and_reason(tmp_path):
    registry = FailureRegistry(SimpleNamespace(media_library_path=tmp_path))
    marker = registry.record("resource", "media:1", "Example", "Cookie: sid=synthetic-cookie",
                             detail={"upstream": [{"api_key": "synthetic-key"}], "retry": 1})
    output = marker.read_text(encoding="utf-8")
    assert "synthetic-" not in output
    payload = json.loads(output)
    assert payload["detail"]["retry"] == 1
    assert payload["title"] == "Example"


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_probe_diagnostics_redact_upstream_data_and_errors(monkeypatch, failed):
    from adapters.quark.direct import DirectQuarkAdapter
    from apps.api.routes.directed_search import probe_result
    from internal.config.settings import get_settings

    result = SimpleNamespace(job_id="job-1", share_url="https://example.invalid/share",
                             share_file_id="file-1", share_parent_id=None,
                             filename="example.mkv", parsed_specs="{}")
    probe = AsyncMock(return_value={"width": 1920, "height": 1080,
                                    "headers": {"Cookie": "sid=synthetic-cookie"},
                                    "message": "token=synthetic-token"})
    if failed:
        probe.side_effect = RuntimeError("Authorization: Bearer synthetic-error")
    monkeypatch.setattr(DirectQuarkAdapter, "probe_share_video", probe)
    monkeypatch.setattr(DirectQuarkAdapter, "aclose", AsyncMock())
    settings = get_settings().model_copy(update={"quark_adapter_mode": "direct"})
    response = await probe_result("job-1", "result-1", SimpleNamespace(get=AsyncMock(return_value=result)),
                                  settings, None)
    assert "synthetic-" not in result.probe_data
    assert "synthetic-" not in json.dumps(response)
    assert response["probe_status"] == ("failed" if failed else "verified")
    if not failed:
        assert response["probe_data"]["width"] == 1920
