"""Database-backed Telegram search-source configuration and health tracking."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.logging import redact_text
from internal.db.models import SearchSourceChannel, SearchSourceConfig


PANSOU_ISSUE_API = "https://api.github.com/repos/fish2018/pansou/issues/4"
PROVIDERS = {"pansou", "custom"}
CHANNEL_ID_RE = re.compile(r"[A-Za-z0-9_]+")


@dataclass(frozen=True)
class ChannelDefinition:
    channel_id: str
    name: str
    enabled: bool = True


async def get_search_source_config(session: AsyncSession) -> SearchSourceConfig:
    config = await session.get(SearchSourceConfig, "default")
    if config is None:
        config = SearchSourceConfig(id="default", provider="pansou")
        session.add(config)
        await session.flush()
    return config


def _channel_id(value: Any) -> str | None:
    candidate = str(value or "").strip()
    candidate = re.sub(r"^https?://t\.me/(?:s/)?", "", candidate, flags=re.I)
    candidate = candidate.lstrip("@").split("/", 1)[0].split("?", 1)[0]
    return candidate if CHANNEL_ID_RE.fullmatch(candidate) else None


def parse_custom_channels(payload: Any) -> list[ChannelDefinition]:
    """Accept a JSON list or {"channels": [...]} and normalize common shapes."""
    rows = payload.get("channels") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ValueError("JSON 必须是频道数组，或包含 channels 数组")

    channels: dict[str, ChannelDefinition] = {}
    for index, row in enumerate(rows, start=1):
        if isinstance(row, str):
            channel_id = _channel_id(row)
            name = channel_id or ""
            enabled = True
        elif isinstance(row, dict):
            channel_id = _channel_id(
                row.get("channel_id") or row.get("username") or row.get("id") or row.get("url")
            )
            name = str(row.get("name") or row.get("title") or channel_id or "").strip()
            enabled = bool(row.get("enabled", True))
        else:
            raise ValueError(f"第 {index} 个频道格式不正确")
        if not channel_id:
            raise ValueError(f"第 {index} 个频道缺少有效的 channel_id")
        channels[channel_id.lower()] = ChannelDefinition(channel_id, name or channel_id, enabled)
    if not channels:
        raise ValueError("JSON 中没有可导入的频道")
    return list(channels.values())


def parse_pansou_channels(issue_body: str) -> list[ChannelDefinition]:
    match = re.search(
        r"TG频道\s*\d+个.*?export\s+CHANNELS=([^\n`]+)", issue_body, re.S | re.I
    )
    if not match:
        raise ValueError("盘搜频道列表格式已变化，无法解析")
    return parse_custom_channels(
        [value.strip() for value in match.group(1).split(",") if value.strip()]
    )


async def replace_provider_channels(
    session: AsyncSession,
    provider: str,
    channels: list[ChannelDefinition],
) -> tuple[int, int, int]:
    if provider not in PROVIDERS:
        raise ValueError("不支持的搜索源")
    existing = {
        row.channel_id.lower(): row
        for row in (
            await session.execute(
                select(SearchSourceChannel).where(SearchSourceChannel.provider == provider)
            )
        ).scalars()
    }
    incoming = {row.channel_id.lower(): row for row in channels}
    created = 0
    updated = 0
    for key, definition in incoming.items():
        row = existing.get(key)
        if row is None:
            session.add(
                SearchSourceChannel(
                    provider=provider,
                    channel_id=definition.channel_id,
                    name=definition.name,
                    enabled=definition.enabled,
                )
            )
            created += 1
        else:
            changed = row.name != definition.name
            row.name = definition.name
            if provider == "custom" and row.enabled != definition.enabled:
                row.enabled = definition.enabled
                changed = True
            updated += int(changed)
    removed_ids = [row.id for key, row in existing.items() if key not in incoming]
    if removed_ids:
        await session.execute(
            delete(SearchSourceChannel).where(SearchSourceChannel.id.in_(removed_ids))
        )
    await session.flush()
    return created, updated, len(removed_ids)


async def sync_pansou_channels(
    session: AsyncSession,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, int]:
    config = await get_search_source_config(session)
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(20, connect=10),
            follow_redirects=True,
            transport=transport,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "StreamWeave/1.0",
            },
        ) as client:
            response = await client.get(PANSOU_ISSUE_API)
            response.raise_for_status()
            channels = parse_pansou_channels(str(response.json().get("body") or ""))
        created, updated, removed = await replace_provider_channels(
            session, "pansou", channels
        )
        config.last_synced_at = datetime.now(timezone.utc)
        config.last_sync_error = None
        await session.flush()
        return {
            "total": len(channels),
            "created": created,
            "updated": updated,
            "removed": removed,
        }
    except Exception as exc:
        config.last_sync_error = redact_text(str(exc) or type(exc).__name__)
        await session.flush()
        raise


async def sync_pansou_if_due(
    session: AsyncSession,
    *,
    max_age: timedelta = timedelta(days=1),
    transport: httpx.AsyncBaseTransport | None = None,
) -> bool:
    """Refresh the selected PanSou catalog without creating another scheduler job."""
    config = await get_search_source_config(session)
    if config.provider != "pansou":
        return False
    now = datetime.now(timezone.utc)
    if config.last_synced_at:
        last_synced_at = config.last_synced_at
        if last_synced_at.tzinfo is None:
            last_synced_at = last_synced_at.replace(tzinfo=timezone.utc)
        if now - last_synced_at < max_age:
            return False
    await sync_pansou_channels(session, transport=transport)
    return True


async def enabled_search_channels(session: AsyncSession) -> list[dict[str, str]]:
    config = await get_search_source_config(session)
    rows = (
        await session.execute(
            select(SearchSourceChannel)
            .where(
                SearchSourceChannel.provider == config.provider,
                SearchSourceChannel.enabled.is_(True),
            )
            .order_by(
                SearchSourceChannel.health_score.desc(),
                SearchSourceChannel.name.asc(),
            )
        )
    ).scalars()
    return [{"name": row.name, "channel_id": row.channel_id} for row in rows]


def _health_score(channel: SearchSourceChannel) -> int:
    if channel.fetch_count <= 0:
        return 0
    success_rate = channel.success_count / channel.fetch_count
    links_per_success = channel.quark_links_found / max(1, channel.success_count)
    latency = channel.average_latency_ms or 20_000
    availability = round(success_rate * 50)
    yield_score = min(35, round(links_per_success * 3))
    latency_score = (
        15
        if latency <= 1_000
        else 10
        if latency <= 3_000
        else 5
        if latency <= 8_000
        else 0
    )
    failure_penalty = min(30, channel.consecutive_failures * 10)
    return max(0, min(100, availability + yield_score + latency_score - failure_penalty))


async def record_channel_probes(
    session: AsyncSession,
    provider: str,
    probes: list[Any],
) -> None:
    if not probes:
        return
    channel_ids = {str(probe.channel_id) for probe in probes}
    rows = (
        await session.execute(
            select(SearchSourceChannel).where(
                SearchSourceChannel.provider == provider,
                SearchSourceChannel.channel_id.in_(channel_ids),
            )
        )
    ).scalars()
    by_id = {row.channel_id: row for row in rows}
    now = datetime.now(timezone.utc)
    for probe in probes:
        row = by_id.get(str(probe.channel_id))
        if row is None:
            continue
        previous_fetches = row.fetch_count
        row.fetch_count += 1
        row.last_checked_at = now
        latency_ms = max(0, int(probe.latency_ms))
        row.average_latency_ms = (
            latency_ms
            if row.average_latency_ms is None
            else round((row.average_latency_ms * previous_fetches + latency_ms) / row.fetch_count)
        )
        if probe.ok:
            if provider == "pansou" and probe.name and row.name == row.channel_id:
                row.name = str(probe.name)[:256]
            row.success_count += 1
            row.consecutive_failures = 0
            row.quark_links_found += max(0, int(probe.link_count))
            row.last_success_at = now
            row.last_error = None
            if probe.last_post_at and (
                row.last_post_at is None or probe.last_post_at > row.last_post_at
            ):
                row.last_post_at = probe.last_post_at
            probe_message_id = getattr(probe, "last_message_id", None)
            if probe_message_id is not None and (
                row.last_message_id is None
                or probe_message_id > row.last_message_id
            ):
                row.last_message_id = probe_message_id
        else:
            row.consecutive_failures += 1
            row.last_error = redact_text(str(probe.error) or "频道抓取失败")[:1000]
        row.health_score = _health_score(row)
        row.health_status = (
            "healthy"
            if row.health_score >= 75
            else "degraded"
            if row.health_score >= 45
            else "unhealthy"
        )
    await session.flush()
