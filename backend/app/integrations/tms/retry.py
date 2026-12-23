"""Bounded exponential backoff with full jitter."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

T = TypeVar("T")

BASE_DELAY_SECONDS = 0.5
MAX_DELAY_SECONDS = 20.0


def backoff_delay(attempt: int, base_delay: float = BASE_DELAY_SECONDS) -> float:
    """Random delay up to base * 2^attempt (attempt starts at 0), capped."""
    return random.uniform(0, min(MAX_DELAY_SECONDS, base_delay * 2**attempt))


async def retry_async(
    operation: Callable[[], Awaitable[T]],
    *,
    retry_on: tuple[type[Exception], ...],
    max_retries: int,
    base_delay: float = BASE_DELAY_SECONDS,
) -> T:
    """Run `operation`, retrying only `retry_on` errors. Everything else fails at once.

    `retry_on` is passed in because the TMS errors live in client.py, which imports this module.
    """
    for attempt in range(max_retries):
        try:
            return await operation()
        except retry_on:
            await asyncio.sleep(backoff_delay(attempt, base_delay))
    return await operation()
