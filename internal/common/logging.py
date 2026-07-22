"""Logging helpers with secret redaction."""

from __future__ import annotations

import logging
import re
from typing import Any

SENSITIVE_PATTERNS = [
    (re.compile(r"(cookie\s*[=:]\s*)([^\s,&;]+)", re.I), r"\1***REDACTED***"),
    (re.compile(r"(authorization\s*[=:]\s*bearer\s+)(\S+)", re.I), r"\1***REDACTED***"),
    (re.compile(r"(api[_-]?key\s*[=:]\s*)(\S+)", re.I), r"\1***REDACTED***"),
    (re.compile(r"(password\s*[=:]\s*)(\S+)", re.I), r"\1***REDACTED***"),
    (re.compile(r"(token\s*[=:]\s*)(\S+)", re.I), r"\1***REDACTED***"),
    (re.compile(r"(play_token\s*[=:]\s*)(\S+)", re.I), r"\1***REDACTED***"),
    (re.compile(r"(X-Emby-Token[=:])(\S+)", re.I), r"\1***REDACTED***"),
    # Strip query secrets from URLs in logs
    (re.compile(r"([?&](?:token|stoken|sign|auth_key|access_token|cookie)=)[^&\s]+", re.I), r"\1***"),
]


def redact_text(text: str) -> str:
    result = text
    for pattern, repl in SENSITIVE_PATTERNS:
        result = pattern.sub(repl, result)
    return result


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: redact_text(str(v)) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    redact_text(a) if isinstance(a, str) else a for a in record.args
                )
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
    # Ensure filter on all existing handlers
    for h in root.handlers:
        if not any(isinstance(f, RedactingFilter) for f in h.filters):
            h.addFilter(RedactingFilter())


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


def safe_dict(data: dict[str, Any], hide_keys: set[str] | None = None) -> dict[str, Any]:
    hide = hide_keys or {
        "cookie",
        "password",
        "token",
        "api_key",
        "play_token",
        "secret",
        "authorization",
    }
    out: dict[str, Any] = {}
    for k, v in data.items():
        if k.lower() in hide or any(h in k.lower() for h in hide):
            out[k] = "***REDACTED***"
        elif isinstance(v, str):
            out[k] = redact_text(v)
        else:
            out[k] = v
    return out
