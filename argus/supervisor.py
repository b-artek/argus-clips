"""Keeping things running: restart delays and a wrapper that restarts a failed task.

One channel failing must never stop the rest, so every long-running piece runs
under one of these.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import Awaitable, Callable

log = logging.getLogger(__name__)


class Backoff:
    """Restart delay that doubles on each failure and resets after a healthy spell."""

    def __init__(self, first: float = 5.0, limit: float = 300.0, healthy_after: float = 600.0):
        self.first, self.limit, self.healthy_after = first, limit, healthy_after
        self._delay = first

    def next(self, ran_for: float) -> float:
        """How long to wait before restarting something that just ran for `ran_for` seconds."""
        if ran_for >= self.healthy_after:
            self._delay = self.first
        delay = self._delay
        self._delay = min(self._delay * 2, self.limit)
        return delay

    def reset(self) -> None:
        self._delay = self.first


class FailureWindow:
    """Counts failures in a sliding window, to decide when to give up."""

    def __init__(self, limit: int = 5, window: float = 1800.0):
        self.limit, self.window = limit, window
        self._times: deque[float] = deque()

    def record(self, now: float | None = None) -> bool:
        """Record a failure. Returns True when the limit has been reached."""
        now = time.monotonic() if now is None else now
        self._times.append(now)
        while self._times and now - self._times[0] > self.window:
            self._times.popleft()
        return len(self._times) >= self.limit

    def clear(self) -> None:
        self._times.clear()


async def supervise(name: str, factory: Callable[[], Awaitable[None]], *,
                    backoff: Backoff | None = None,
                    on_give_up: Callable[[str, BaseException], None] | None = None,
                    fatal: tuple[type[BaseException], ...] = ()) -> None:
    """Run `factory()` forever, restarting it when it fails. Exceptions in `fatal` end it instead."""
    backoff = backoff or Backoff()
    while True:
        started = time.monotonic()
        try:
            await factory()
            log.warning("%s ended; restarting", name)
        except asyncio.CancelledError:
            raise
        except fatal as e:
            log.error("%s stopped for good: %s", name, e)
            if on_give_up is not None:
                on_give_up(name, e)
            return
        except Exception:
            log.exception("%s crashed; restarting", name)
        await asyncio.sleep(backoff.next(time.monotonic() - started))
