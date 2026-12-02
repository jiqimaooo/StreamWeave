"""Admin audit log helper backed by the audit_logs table."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.logging import redact_text, safe_dict
from internal.db.models import AuditLog


async def record_audit_log(
    db: AsyncSession,
    *,
    actor: str | None,
    action: str,
    detail: dict[str, Any] | str | None = None,
) -> AuditLog:
    """Persist an admin audit record with automatic secret redaction."""
    if isinstance(detail, dict):
        serialized = json.dumps(safe_dict(detail), ensure_ascii=False)
    elif detail is None:
        serialized = None
    else:
        serialized = redact_text(str(detail))[:2000]
    row = AuditLog(
        actor=(actor or "system")[:128],
        action=action[:128],
        detail=serialized,
    )
    db.add(row)
    await db.flush()
    return row
