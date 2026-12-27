"""Cancellation-safe priority gate for shared Supabase HTTP capacity."""
from __future__ import annotations

import asyncio
import contextvars
import heapq
import itertools
import time

from pre_launch_metrics import increment, observe_ms
from contextlib import asynccontextmanager

_PRIORITY = {"emergency_sell": 0, "sell": 1, "buy_top": 2, "buy": 3, "buy_low": 4, "background": 5}
_current_priority = contextvars.ContextVar("supabase_request_priority", default="background")


class PriorityRequestGate:
    """Bounded FIFO-within-priority gate; higher-priority waiters go first."""

    def __init__(self, capacity: int = 2):
        if not isinstance(capacity, int) or capacity < 1:
            raise ValueError("capacity must be a positive integer")
        self.capacity = capacity
        self._active = 0
        self._waiters = []
        self._sequence = itertools.count()
        self._lock = asyncio.Lock()
        self.wait_count = 0
        self.total_wait_ms = 0.0
        self.max_wait_ms = 0.0

    async def acquire(self, priority: str | None = None) -> float:
        name = priority or _current_priority.get()
        rank = _PRIORITY.get(name, _PRIORITY["background"])
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        started = time.monotonic()
        waiter = (rank, next(self._sequence), future)
        async with self._lock:
            heapq.heappush(self._waiters, waiter)
            self._dispatch_locked()
        try:
            await future
        except asyncio.CancelledError:
            async with self._lock:
                if future.done() and not future.cancelled():
                    self._active -= 1
                else:
                    future.cancel()
                self._dispatch_locked()
            raise
        waited_ms = (time.monotonic() - started) * 1000.0
        self.wait_count += 1
        self.total_wait_ms += waited_ms
        self.max_wait_ms = max(self.max_wait_ms, waited_ms)
        observe_ms("supabase_priority_wait", waited_ms)
        observe_ms(f"supabase_priority_wait_{priority}", waited_ms)
        increment(f"supabase_priority_acquires_{priority}")
        return waited_ms

    async def release(self) -> None:
        async with self._lock:
            if self._active <= 0:
                raise RuntimeError("priority gate released without acquire")
            self._active -= 1
            self._dispatch_locked()

    def _dispatch_locked(self) -> None:
        while self._active < self.capacity and self._waiters:
            _, _, future = heapq.heappop(self._waiters)
            if future.cancelled():
                continue
            self._active += 1
            future.set_result(True)

    @asynccontextmanager
    async def slot(self, priority: str | None = None):
        waited_ms = await self.acquire(priority)
        try:
            yield waited_ms
        finally:
            await self.release()

    def snapshot(self) -> dict:
        return {
            "capacity": self.capacity,
            "active": self._active,
            "queued": len(self._waiters),
            "waitCount": self.wait_count,
            "averageWaitMs": round(self.total_wait_ms / self.wait_count, 2) if self.wait_count else 0.0,
            "maxWaitMs": round(self.max_wait_ms, 2),
        }


@asynccontextmanager
async def priority_context(priority: str):
    if priority not in _PRIORITY:
        raise ValueError("unknown Supabase request priority")
    token = _current_priority.set(priority)
    try:
        yield
    finally:
        _current_priority.reset(token)


def current_priority_name() -> str:
    return _current_priority.get()
