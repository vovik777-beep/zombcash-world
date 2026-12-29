"""Cancellation-safe priority gate with reserved capacity for urgent SELL traffic."""
from __future__ import annotations

import asyncio
import contextvars
import heapq
import itertools
import time
from contextlib import asynccontextmanager

_PRIORITY = {"emergency_sell": 0, "sell": 1, "buy_top": 2, "buy": 3, "buy_low": 4, "background": 5}
_SELL_PRIORITIES = frozenset({_PRIORITY["emergency_sell"], _PRIORITY["sell"]})
_PRIORITY_NAMES = {rank: name for name, rank in _PRIORITY.items()}
_current_priority = contextvars.ContextVar("supabase_request_priority", default="background")


class PriorityRequestGate:
    """Bounded FIFO-within-priority gate; SELL retains reserved dispatch capacity."""

    def __init__(self, capacity: int = 2, reserved_sell_capacity: int = 0):
        if not isinstance(capacity, int) or capacity < 1:
            raise ValueError("capacity must be a positive integer")
        if (not isinstance(reserved_sell_capacity, int)
                or reserved_sell_capacity < 0
                or reserved_sell_capacity >= capacity):
            raise ValueError("reserved_sell_capacity must be between zero and capacity - 1")
        self.capacity = capacity
        self.reserved_sell_capacity = reserved_sell_capacity
        self._active = 0
        self._active_by_priority: dict[int, int] = {}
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
                    self._decrement_active_locked(rank)
                else:
                    future.cancel()
                self._dispatch_locked()
            raise
        waited_ms = (time.monotonic() - started) * 1000.0
        self.wait_count += 1
        self.total_wait_ms += waited_ms
        self.max_wait_ms = max(self.max_wait_ms, waited_ms)
        return waited_ms

    async def release(self, priority: str | None = None) -> None:
        async with self._lock:
            if self._active <= 0:
                raise RuntimeError("priority gate released without acquire")
            if priority is None:
                # The request's context remains active until its HTTP call exits.
                # Fall back to the highest numeric active rank for legacy callers.
                contextual_rank = _PRIORITY.get(_current_priority.get(), _PRIORITY["background"])
                if self._active_by_priority.get(contextual_rank, 0):
                    rank = contextual_rank
                else:
                    ranks = [rank for rank, count in self._active_by_priority.items() if count]
                    rank = max(ranks)
            else:
                rank = _PRIORITY.get(priority, _PRIORITY["background"])
                if self._active_by_priority.get(rank, 0) <= 0:
                    raise RuntimeError("priority gate released with mismatched priority")
            self._decrement_active_locked(rank)
            self._dispatch_locked()

    def _decrement_active_locked(self, rank: int) -> None:
        self._active -= 1
        remaining = self._active_by_priority.get(rank, 0) - 1
        if remaining > 0:
            self._active_by_priority[rank] = remaining
        else:
            self._active_by_priority.pop(rank, None)

    def _dispatch_locked(self) -> None:
        non_sell_limit = self.capacity - self.reserved_sell_capacity
        while self._active < self.capacity and self._waiters:
            deferred = []
            selected = None
            # A background/BUY waiter at the heap head must not hide a waiting
            # SELL when non-SELL traffic has reached its lower concurrency cap.
            while self._waiters:
                item = heapq.heappop(self._waiters)
                rank, _, future = item
                if future.cancelled():
                    continue
                if rank in _SELL_PRIORITIES or self._active < non_sell_limit:
                    selected = item
                    break
                deferred.append(item)
            for item in deferred:
                heapq.heappush(self._waiters, item)
            if selected is None:
                break
            rank, _, future = selected
            self._active += 1
            self._active_by_priority[rank] = self._active_by_priority.get(rank, 0) + 1
            future.set_result(True)

    @asynccontextmanager
    async def slot(self, priority: str | None = None):
        name = priority or _current_priority.get()
        waited_ms = await self.acquire(name)
        try:
            yield waited_ms
        finally:
            await self.release(name)

    def snapshot(self) -> dict:
        queued_by_priority: dict[str, int] = {}
        for rank, _, future in self._waiters:
            if not future.cancelled():
                name = _PRIORITY_NAMES.get(rank, "background")
                queued_by_priority[name] = queued_by_priority.get(name, 0) + 1
        active_by_priority = {
            _PRIORITY_NAMES.get(rank, "background"): count
            for rank, count in self._active_by_priority.items()
        }
        return {
            "capacity": self.capacity,
            "reservedSellCapacity": self.reserved_sell_capacity,
            "active": self._active,
            "activeByPriority": active_by_priority,
            "queued": sum(queued_by_priority.values()),
            "queuedByPriority": queued_by_priority,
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
