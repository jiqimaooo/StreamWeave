"""Factory for Quark adapters."""

from __future__ import annotations

import asyncio

from adapters.quark.base import QuarkTransferAdapter
from adapters.quark.direct import DirectQuarkAdapter
from adapters.quark.mock import MockQuarkAdapter
from adapters.quark.real import RealQuarkAdapter
from internal.common.logging import get_logger
from internal.config.settings import Settings, get_settings
from internal.config.runtime import settings_fingerprint

logger = get_logger(__name__)

_adapter: QuarkTransferAdapter | None = None
_adapter_fingerprint: tuple[str, ...] | None = None
_closing_tasks: set[asyncio.Task] = set()


def _retire(adapter: QuarkTransferAdapter | None) -> None:
    if adapter is None or not hasattr(adapter, "aclose"):
        return
    if hasattr(adapter, "retire"):
        adapter.retire()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(adapter.aclose())
    _closing_tasks.add(task)
    task.add_done_callback(_closed)


def _closed(task: asyncio.Task) -> None:
    _closing_tasks.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.warning("Retired Quark client could not close", exc_info=task.exception())


async def shutdown_quark_adapters() -> None:
    global _adapter, _adapter_fingerprint
    adapter, _adapter = _adapter, None
    _adapter_fingerprint = None
    _retire(adapter)
    if _closing_tasks:
        await asyncio.gather(*list(_closing_tasks), return_exceptions=True)


def get_quark_adapter(settings: Settings | None = None) -> QuarkTransferAdapter:
    global _adapter, _adapter_fingerprint
    settings = settings or get_settings()
    mode = (settings.quark_adapter_mode or "mock").lower()
    fingerprint = settings_fingerprint(settings)
    if _adapter is not None and _adapter_fingerprint == fingerprint:
        return _adapter

    if mode == "direct":
        adapter = DirectQuarkAdapter(settings)
        adapter._mode = "direct"  # type: ignore[attr-defined]
    elif mode == "real":
        if not settings.quark_api_base:
            logger.warning(
                "QUARK_ADAPTER_MODE=real but QUARK_API_BASE empty; falling back to mock"
            )
            adapter: QuarkTransferAdapter = MockQuarkAdapter(settings)
            adapter._mode = "mock"  # type: ignore[attr-defined]
        else:
            adapter = RealQuarkAdapter(settings)
            adapter._mode = "real"  # type: ignore[attr-defined]
    else:
        adapter = MockQuarkAdapter(settings)
        adapter._mode = "mock"  # type: ignore[attr-defined]

    _retire(_adapter)
    _adapter = adapter
    _adapter_fingerprint = fingerprint
    logger.info("Quark adapter mode: %s", getattr(adapter, "_mode", mode))
    return adapter


def reset_quark_adapter() -> None:
    global _adapter, _adapter_fingerprint
    _retire(_adapter)
    _adapter = None
    _adapter_fingerprint = None
