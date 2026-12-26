"""Bounded in-memory metrics for the Pre-Launch pipeline.

Samples are kept in fixed-size deques and are never written to Supabase.
The lock allows the ShredStream SDK thread and asyncio workers to share counters safely.
"""
from __future__ import annotations

import math
import threading
import time
from collections import defaultdict, deque


class PreLaunchMetrics:
    def __init__(self, sample_capacity: int = 256):
        self._sample_capacity = max(32, int(sample_capacity))
        self._lock = threading.Lock()
        self._counters = defaultdict(int)
        self._gauges = {}
        self._samples = defaultdict(lambda: deque(maxlen=self._sample_capacity))

    def increment(self, name: str, amount: int = 1) -> None:
        key = str(name)[:80]
        with self._lock:
            self._counters[key] += int(amount)

    def set_gauge(self, name: str, value) -> None:
        key = str(name)[:80]
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            return
        if not math.isfinite(numeric):
            return
        with self._lock:
            self._gauges[key] = numeric

    def observe_ms(self, name: str, value_ms) -> None:
        key = str(name)[:80]
        try:
            numeric = float(value_ms)
        except (TypeError, ValueError):
            return
        if not math.isfinite(numeric) or numeric < 0:
            return
        with self._lock:
            self._samples[key].append(numeric)

    @staticmethod
    def _percentile(values: list[float], percentile: float):
        if not values:
            return None
        ordered = sorted(values)
        index = max(0, min(len(ordered) - 1, math.ceil(percentile * len(ordered)) - 1))
        return round(ordered[index], 3)

    def snapshot(self) -> dict:
        with self._lock:
            counters = dict(self._counters)
            gauges = dict(self._gauges)
            samples = {key: list(values) for key, values in self._samples.items()}
        latency = {}
        for key, values in samples.items():
            latency[key] = {
                "count": len(values),
                "p50_ms": self._percentile(values, 0.50),
                "p95_ms": self._percentile(values, 0.95),
                "max_ms": round(max(values), 3) if values else None,
            }
        return {
            "updated_at_ms": int(time.time() * 1000),
            "sample_capacity": self._sample_capacity,
            "counters": counters,
            "gauges": gauges,
            "latency_ms": latency,
        }


PRE_LAUNCH_METRICS = PreLaunchMetrics()


def increment(name: str, amount: int = 1) -> None:
    PRE_LAUNCH_METRICS.increment(name, amount)


def set_gauge(name: str, value) -> None:
    PRE_LAUNCH_METRICS.set_gauge(name, value)


def observe_ms(name: str, value_ms) -> None:
    PRE_LAUNCH_METRICS.observe_ms(name, value_ms)


def snapshot() -> dict:
    return PRE_LAUNCH_METRICS.snapshot()
