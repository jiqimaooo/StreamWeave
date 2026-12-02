"""Bounded retries for automatic resource recovery."""
from datetime import timedelta

MAX_RESOURCE_FAILURES = 6
_DELAYS = (60, 300, 1800, 7200, 21600)


def resource_retry_delay(attempts: int) -> timedelta:
    return timedelta(seconds=_DELAYS[min(max(attempts - 1, 0), len(_DELAYS) - 1)])
