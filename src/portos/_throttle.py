"""Client-side throttle: a cap on concurrent requests and an optional requests-per-second bucket."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import threading
import typing as _t

__all__ = ["Throttle"]


@dataclasses.dataclass(frozen=True)
class Throttle:
    """Limits this client's request rate. Off by default (``PortOS(throttle=None)``).

    Attributes:
        max_concurrent: at most this many requests in flight at once (None: no cap).
        requests_per_second: start at most this many requests per second, on average (None: no limit).
        burst: how many requests may start back to back before the rate applies.

    Every attempt (retries too) takes a slot. Waits use the client's injected ``sleep`` and ``clock``.
    """

    max_concurrent: int | None = None
    requests_per_second: float | None = None
    burst: int = 1

    def __post_init__(self) -> None:
        if self.max_concurrent is not None and self.max_concurrent < 1:
            raise ValueError("max_concurrent must be at least 1")
        if self.requests_per_second is not None and self.requests_per_second <= 0:
            raise ValueError("requests_per_second must be positive")
        if self.burst < 1:
            raise ValueError("burst must be at least 1")


class _Bucket:
    """GCRA token bucket: ``reserve()`` books the next start time and returns how long to wait."""

    def __init__(self, rate: float, burst: int, clock: _t.Callable[[], float]) -> None:
        self._interval = 1.0 / rate
        self._burst = burst
        self._clock = clock
        self._tat = float("-inf")
        self._lock = threading.Lock()

    def reserve(self) -> float:
        with self._lock:
            now = self._clock()
            tat = max(self._tat, now)
            wait = max(0.0, tat - (self._burst - 1) * self._interval - now)
            self._tat = tat + self._interval
            return wait


class SyncThrottle:
    def __init__(self, cfg: Throttle, clock: _t.Callable[[], float], sleep: _t.Callable[[float], None]) -> None:
        self._sem = threading.BoundedSemaphore(cfg.max_concurrent) if cfg.max_concurrent else None
        self._bucket = _Bucket(cfg.requests_per_second, cfg.burst, clock) if cfg.requests_per_second else None
        self._sleep = sleep

    @contextlib.contextmanager
    def slot(self) -> _t.Iterator[None]:
        if self._sem is not None:
            self._sem.acquire()
        try:
            if self._bucket is not None:
                wait = self._bucket.reserve()
                if wait > 0:
                    self._sleep(wait)
            yield
        finally:
            if self._sem is not None:
                self._sem.release()


class AsyncThrottle:
    def __init__(self, cfg: Throttle, clock: _t.Callable[[], float], sleep: _t.Callable[[float], _t.Awaitable[None]]) -> None:
        self._limit = cfg.max_concurrent
        self._sem: asyncio.Semaphore | None = None
        self._bucket = _Bucket(cfg.requests_per_second, cfg.burst, clock) if cfg.requests_per_second else None
        self._sleep = sleep

    @contextlib.asynccontextmanager
    async def slot(self) -> _t.AsyncIterator[None]:
        if self._limit is not None and self._sem is None:
            self._sem = asyncio.Semaphore(self._limit)
        sem = self._sem
        if sem is not None:
            await sem.acquire()
        try:
            if self._bucket is not None:
                wait = self._bucket.reserve()
                if wait > 0:
                    await self._sleep(wait)
            yield
        finally:
            if sem is not None:
                sem.release()
