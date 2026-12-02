"""Bound concurrent share requests and pace calls to the upstream API."""
import asyncio
import time
from contextlib import asynccontextmanager
from weakref import WeakKeyDictionary

REQUEST_INTERVAL = 0.5
_states = WeakKeyDictionary()


class QuarkShareUnavailable(RuntimeError):
    pass


def _state():
    loop = asyncio.get_running_loop()
    if loop not in _states:
        _states[loop] = {"semaphore": asyncio.Semaphore(2), "pace": asyncio.Lock(),
                         "next_request": 0.0}
    return _states[loop]


@asynccontextmanager
async def share_request():
    state = _state()
    async with state["semaphore"]:
        async with state["pace"]:
            await asyncio.sleep(max(0, state["next_request"] - time.monotonic()))
            state["next_request"] = time.monotonic() + REQUEST_INTERVAL
        yield
