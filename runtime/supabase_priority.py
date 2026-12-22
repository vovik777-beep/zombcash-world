"""Cancellation-safe bounded priority gate for shared Supabase HTTP capacity."""
from __future__ import annotations

import asyncio
import contextvars
import heapq
import itertools
import time
from contextlib import asynccontextmanager

_PRIORITY = {"emergency_sell": 0, "sell": 1, "buy": 2, "background": 3}


class PriorityQueueFull(asyncio.TimeoutError):
    """Raised when bounded admission cannot safely accept another request."""


_current_priority = contextvars.ContextVar("supabase_request_priority", default="background")


class PriorityRequestGate:
    """Bounded FIFO-within-priority gate; SELL can displace queued low-priority work."""

    def __init__(self, capacity: int = 2, max_waiters: int = 128,
                 reserved_waiters: int = 16):
        if not isinstance(capacity, int) or capacity < 1:
            raise ValueError("capacity must be a positive integer")
        if not isinstance(max_waiters, int) or max_waiters < 1:
            raise ValueError("max_waiters must be a positive integer")
        if (not isinstance(reserved_waiters, int) or reserved_waiters < 0
                or reserved_waiters > max_waiters):
            raise ValueError("reserved_waiters must be between zero and max_waiters")
        self.capacity = capacity
        self.max_waiters = max_waiters
        self.reserved_waiters = reserved_waiters
        self._active = 0
        self._waiters = []
        self._sequence = itertools.count()
        self._lock = asyncio.Lock()
        self.wait_count = 0
        self.total_wait_ms = 0.0
        self.max_wait_ms = 0.0
        self.rejected_count = 0
        self.preempted_count = 0
        self.peak_queued = 0

    def _purge_done_waiters_locked(self) -> None:
        if any(future.done() for _, _, future in self._waiters):
            self._waiters = [
                waiter for waiter in self._waiters if not waiter[2].done()
            ]
            heapq.heapify(self._waiters)

    async def acquire(self, priority: str | None = None) -> float:
        name = priority or _current_priority.get()
        rank = _PRIORITY.get(name, _PRIORITY["background"])
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        started = time.monotonic()
        waiter = (rank, next(self._sequence), future)
        async with self._lock:
            self._purge_done_waiters_locked()
            pending = len(self._waiters)
            low_priority_limit = self.max_waiters - self.reserved_waiters

            # Keep admission capacity for SELL/reconciliation. Low-priority
            # requests fail before they can grow an unbounded waiter heap.
            if rank >= _PRIORITY["buy"] and pending >= low_priority_limit:
                self.rejected_count += 1
                raise PriorityQueueFull("Supabase priority queue full")

            if rank <= _PRIORITY["sell"] and pending >= self.max_waiters:
                # A critical request may replace queued BUY/background work,
                # but never evicts another SELL or emergency SELL.
                victim = max(
                    (item for item in self._waiters if item[0] > _PRIORITY["sell"]),
                    key=lambda item: (item[0], item[1]),
                    default=None,
                )
                if victim is None:
                    self.rejected_count += 1
                    raise PriorityQueueFull("Supabase critical request queue full")
                self._waiters.remove(victim)
                heapq.heapify(self._waiters)
                if not victim[2].done():
                    victim[2].set_exception(
                        PriorityQueueFull("Supabase request preempted by SELL priority")
                    )
                self.preempted_count += 1

            heapq.heappush(self._waiters, waiter)
            self.peak_queued = max(self.peak_queued, len(self._waiters))
            self._dispatch_locked()
        try:
            await future
        except asyncio.CancelledError:
            async with self._lock:
                if future.done() and not future.cancelled():
                    if future.exception() is None:
                        self._active -= 1
                elif not future.done():
                    future.cancel()
                self._purge_done_waiters_locked()
                self._dispatch_locked()
            raise
        waited_ms = (time.monotonic() - started) * 1000.0
        self.wait_count += 1
        self.total_wait_ms += waited_ms
        self.max_wait_ms = max(self.max_wait_ms, waited_ms)
        return waited_ms

    async def release(self) -> None:
        async with self._lock:
            if self._active <= 0:
                raise RuntimeError("priority gate released without acquire")
            self._active -= 1
            self._dispatch_locked()

    def _dispatch_locked(self) -> None:
        self._purge_done_waiters_locked()
        while self._active < self.capacity and self._waiters:
            _, _, future = heapq.heappop(self._waiters)
            if future.done():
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
        queued = sum(1 for _, _, future in self._waiters if not future.done())
        return {
            "capacity": self.capacity,
            "active": self._active,
            "queued": queued,
            "maxWaiters": self.max_waiters,
            "reservedWaiters": self.reserved_waiters,
            "waitCount": self.wait_count,
            "averageWaitMs": round(self.total_wait_ms / self.wait_count, 2) if self.wait_count else 0.0,
            "maxWaitMs": round(self.max_wait_ms, 2),
            "rejected": self.rejected_count,
            "preempted": self.preempted_count,
            "peakQueued": self.peak_queued,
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
