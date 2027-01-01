"""Factory for Quark adapters."""

from __future__ import annotations

import asyncio
import threading

from adapters.quark.base import QuarkTransferAdapter
from adapters.quark.direct import DirectQuarkAdapter
from adapters.quark.mock import MockQuarkAdapter
from adapters.quark.real import RealQuarkAdapter
from internal.common.logging import get_logger
from internal.config.settings import Settings, get_settings
from internal.config.runtime import settings_fingerprint

logger = get_logger(__name__)

_adapter_lock = threading.Lock()
_adapter: QuarkTransferAdapter | None = None
_adapter_fingerprint: tuple[str, ...] | None = None
_closing_tasks: set[asyncio.Task] = set()
_pending_close: list[QuarkTransferAdapter] = []


def _needs_async_close(adapter: QuarkTransferAdapter) -> bool:
    if not hasattr(adapter, "aclose"):
        return False
    # DirectQuarkAdapter lazily creates _shared_client; skip scheduling if never opened.
    if hasattr(adapter, "_shared_client") and getattr(adapter, "_shared_client") is None:
        return False
    return True


def _schedule_pending_closes() -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    with _adapter_lock:
        queued = list(_pending_close)
        _pending_close.clear()
    for item in queued:
        if not _needs_async_close(item):
            continue
        task = loop.create_task(item.aclose())
        _closing_tasks.add(task)
        task.add_done_callback(_closed)


def _retire(adapter: QuarkTransferAdapter | None) -> None:
    if adapter is None or not hasattr(adapter, "aclose"):
        return
    if hasattr(adapter, "retire"):
        adapter.retire()
    if not _needs_async_close(adapter):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        with _adapter_lock:
            _pending_close.append(adapter)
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
    with _adapter_lock:
        adapter, _adapter = _adapter, None
        _adapter_fingerprint = None
    _retire(adapter)
    _schedule_pending_closes()
    if _closing_tasks:
        await asyncio.gather(*list(_closing_tasks), return_exceptions=True)


def get_quark_adapter(settings: Settings | None = None) -> QuarkTransferAdapter:
    global _adapter, _adapter_fingerprint
    _schedule_pending_closes()
    settings = settings or get_settings()
    mode = (settings.quark_adapter_mode or "mock").lower()
    fingerprint = settings_fingerprint(settings)
    with _adapter_lock:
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

        previous = _adapter
        _adapter = adapter
        _adapter_fingerprint = fingerprint
    _retire(previous)
    logger.info("Quark adapter mode: %s", getattr(adapter, "_mode", mode))
    return adapter


def reset_quark_adapter() -> None:
    global _adapter, _adapter_fingerprint
    with _adapter_lock:
        previous = _adapter
        _adapter = None
        _adapter_fingerprint = None
    _retire(previous)
