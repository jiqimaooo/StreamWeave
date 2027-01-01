"""Worker liveness, separate from API and dependency readiness."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import time

from internal.common.redis import get_redis_client

HEALTH_FILE = Path("/tmp/streamweave-worker-health.json")
HEALTH_KEY = "streamweave:worker:heartbeat"
MAX_AGE_SECONDS = 60


async def publish_heartbeat() -> None:
    payload = json.dumps({"timestamp": time.time(), "pid": os.getpid()})
    # Write local liveness file first so transient Redis outages never fail
    # container HEALTHCHECK and cause unnecessary worker restarts.
    temporary = HEALTH_FILE.with_name(f"{HEALTH_FILE.name}.{os.getpid()}.tmp")
    temporary.write_text(payload)
    temporary.replace(HEALTH_FILE)
    try:
        client = await get_redis_client()
        if client is not None:
            async with asyncio.timeout(5):
                await client.set(HEALTH_KEY, payload, ex=MAX_AGE_SECONDS)
    except Exception:  # noqa: BLE001
        pass


def assess_heartbeat(payload: str | bytes | None) -> dict:
    try:
        data = json.loads(payload or "{}")
        age = time.time() - float(data["timestamp"])
        return {"ok": 0 <= age <= MAX_AGE_SECONDS, "age_seconds": round(age, 1),
                "message": "Worker 正在运行" if 0 <= age <= MAX_AGE_SECONDS else "Worker 心跳已过期"}
    except (ValueError, TypeError, KeyError):
        return {"ok": False, "age_seconds": None, "message": "尚未收到 Worker 心跳"}


async def worker_status() -> dict:
    try:
        client = await get_redis_client()
        async with asyncio.timeout(5):
            return assess_heartbeat(await client.get(HEALTH_KEY) if client else None)
    except Exception:
        return {"ok": False, "age_seconds": None, "message": "无法读取 Worker 心跳，请检查 Redis"}


if __name__ == "__main__":
    try:
        result = assess_heartbeat(HEALTH_FILE.read_text())
    except OSError:
        result = {"ok": False}
    raise SystemExit(0 if result["ok"] else 1)
