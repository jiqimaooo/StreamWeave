"""Logging helpers with secret redaction."""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import urlsplit

REDACTED = "***REDACTED***"
_SECRET_NAME = (
    r"[\w-]*(?:cookie|password|passwd|token|api[_-]?key|secret|authorization|"
    r"auth[_-]?key|private[_-]?key|credentials?|access[_-]?key(?:[_-]?id)?|"
    r"key[_-]?id|signature)[\w-]*|sign(?:ature)?"
)
_QUOTED_SECRET = re.compile(
    rf"(?P<prefix>(?<![\w-])[\"']?(?:{_SECRET_NAME})[\"']?\s*[=:]\s*)"
    r"(?P<quote>[\"'])(?:\\.|(?!(?P=quote))[\s\S])*(?P=quote)",
    re.I,
)
_HEADER_SECRET = re.compile(
    r"((?<![\w-])(?:set[-_])?(?:cookie|authorization)\s*[=:]\s*)"
    r"[^\r\n]*(?:\r?\n[ \t]+[^\r\n]*)*",
    re.I,
)
_BARE_SECRET = re.compile(
    rf"((?<![\w-])(?:{_SECRET_NAME})\s*[=:]\s*)[^\s,;&\"'\]}}]+",
    re.I,
)
_URL_PASSWORD = re.compile(r"(://[^/\s:@]+:)[^@\s/]+(@)")
_TELEGRAM_BOT_TOKEN = re.compile(r"(/bot)([^/\s?&#]+)(/)", re.I)
_QUARK_QUERY_SECRET = re.compile(r"([?&](?:st|stoken|kps|sign|sig|vcode)=)[^&\s\"'\]}]+", re.I)
_RECORD_FIELDS = frozenset(logging.makeLogRecord({}).__dict__)


def strip_url_query(url: str) -> str:
    """Return scheme://host/path without query/fragment or embedded credentials."""
    try:
        parsed = urlsplit(str(url))
    except ValueError:
        return redact_text(str(url))
    if not parsed.scheme or not parsed.netloc:
        return redact_text(str(url).split("?", 1)[0])
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port else host
    return f"{parsed.scheme}://{netloc}{parsed.path}"


def format_exception_safe(exc: BaseException) -> str:
    """Format an exception cleanly without leaking signed URL query parameters."""
    try:
        import httpx

        if isinstance(exc, httpx.HTTPStatusError):
            req = exc.request
            safe_url = strip_url_query(str(req.url)) if req is not None else ""
            code = exc.response.status_code if exc.response is not None else "unknown"
            return f"HTTPStatusError(status={code}, url={safe_url})"
        if isinstance(exc, httpx.RequestError):
            req = exc.request
            safe_url = strip_url_query(str(req.url)) if req is not None else ""
            return f"{type(exc).__name__}(url={safe_url})" if safe_url else type(exc).__name__
    except Exception:  # noqa: BLE001
        pass
    return redact_text(str(exc) or type(exc).__name__)


def redact_text(text: str) -> str:
    result = _QUOTED_SECRET.sub(
        lambda match: match["prefix"] + match["quote"] + REDACTED + match["quote"],
        text,
    )
    # Cookie headers contain multiple credentials separated by semicolons;
    # folded continuation lines belong to the same header.
    result = _HEADER_SECRET.sub(lambda match: match[1] + REDACTED, result)
    result = _BARE_SECRET.sub(lambda match: match[1] + REDACTED, result)
    result = _URL_PASSWORD.sub(lambda match: match[1] + REDACTED + match[2], result)
    result = _TELEGRAM_BOT_TOKEN.sub(lambda match: match[1] + REDACTED + match[3], result)
    result = _QUARK_QUERY_SECRET.sub(lambda match: match[1] + REDACTED, result)
    return result


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, dict):
            record.msg = safe_dict(record.msg)
        record.args = _redact_value(record.args)
        # Render before text redaction so "password=%s" cannot hide its value
        # in a separate argument; keep level, source location and timestamps.
        # Uvicorn's access formatter unpacks its five arguments itself.
        if not (record.name == "uvicorn.access" and isinstance(record.args, tuple)
                and len(record.args) == 5):
            color_message = getattr(record, "color_message", None)
            if isinstance(color_message, str):
                record.color_message = redact_text(
                    color_message % record.args if record.args else color_message
                )
            record.msg = redact_text(record.getMessage())
            record.args = ()
        if record.exc_info:
            record.exc_text = redact_text(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = redact_text(record.exc_text)
        if record.stack_info:
            record.stack_info = redact_text(record.stack_info)
        for name in record.__dict__.keys() - _RECORD_FIELDS:
            record.__dict__[name] = safe_dict({name: record.__dict__[name]})[name]
        return True


def setup_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        handler.addFilter(RedactingFilter())
        root.addHandler(handler)
    root.setLevel(level)
    # httpx logs complete request URLs at INFO; Quark URLs contain short-lived
    # playback credentials in their query string.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    # Uvicorn access/error handlers need their own filters: they do not all
    # propagate to the root logger, and access messages include request URLs.
    for target in (root, logging.getLogger("uvicorn"), logging.getLogger("uvicorn.access"),
                   logging.getLogger("uvicorn.error")):
        for handler in target.handlers:
            if not any(isinstance(f, RedactingFilter) for f in handler.filters):
                handler.addFilter(RedactingFilter())


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


def _redact_value(value: Any, hide_keys: set[str] | None = None) -> Any:
    if isinstance(value, dict):
        return safe_dict(value, hide_keys)
    if isinstance(value, (list, tuple)):
        return type(value)(_redact_value(item, hide_keys) for item in value)
    if isinstance(value, str):
        return redact_text(value)
    return value


def safe_dict(data: dict[str, Any], hide_keys: set[str] | None = None) -> dict[str, Any]:
    return {
        key: REDACTED
        if re.fullmatch(_SECRET_NAME, str(key), re.I)
        or any(hidden.lower() in str(key).lower() for hidden in (hide_keys or set()))
        else _redact_value(value, hide_keys)
        for key, value in data.items()
    }
