"""Single-process fail-closed Supabase circuit (no mutation replay)."""
import json
import math
import random
import time


class SupabaseCircuit:
    def __init__(self, *, clock=time.monotonic, initial_delay=60.0,
                 max_delay=600.0, confirmation_delay=15.0, ramp_seconds=30.0,
                 jitter_ratio=0.1, random_fn=random.random):
        if not isinstance(jitter_ratio, (int, float)) or not 0 <= jitter_ratio <= 0.5:
            raise ValueError("jitter_ratio must be between zero and 0.5")
        self.clock = clock
        self.initial_delay = initial_delay
        self.max_delay = max_delay
        self.confirmation_delay = confirmation_delay
        self.ramp_seconds = ramp_seconds
        self.jitter_ratio = float(jitter_ratio)
        self.random_fn = random_fn
        self.generation = 0
        self.state = "closed"
        self.due = 0.0
        self.delay = initial_delay
        self.good_probes = 0
        self.reason = None
        self.suppressed = 0
        self.ramp_until = 0.0
        self.next_dispatch = 0.0

    def _jittered_delay(self, seconds):
        if self.jitter_ratio <= 0:
            return float(seconds)
        try:
            sample = float(self.random_fn())
        except (TypeError, ValueError, OverflowError):
            sample = 0.5
        sample = min(1.0, max(0.0, sample))
        factor = 1.0 + self.jitter_ratio * (2.0 * sample - 1.0)
        return max(1.0, float(seconds) * factor)

    def require_initial_probe(self):
        """After restart verify a DB round-trip before running any workload."""
        if self.fail("startup_health_check", self.generation):
            self.due = self.clock()

    def available(self):
        return self.state == "closed"

    def admit(self, generation=None):
        if not self.available() or (generation is not None and generation != self.generation):
            self.suppressed += 1
            raise RuntimeError("Supabase timeout backoff active")
        return self.generation

    def fail(self, reason, generation):
        """Only a failure from the current healthy generation can trip once."""
        if self.state != "closed" or generation != self.generation:
            return False
        self.generation += 1
        self.state = "open"
        self.reason = reason
        self.good_probes = 0
        self.due = self.clock() + self._jittered_delay(self.delay)
        self.next_dispatch = 0.0
        return True

    def claim_probe(self):
        if self.state != "open" or self.clock() < self.due:
            return None
        self.state = "probing"
        return self.generation

    def finish_probe(self, generation, *, ok, reason=None):
        if self.state != "probing" or generation != self.generation:
            return False
        now = self.clock()
        if not ok:
            self.good_probes = 0
            self.delay = min(self.max_delay, self.delay * 2)
            self.due = now + self._jittered_delay(self.delay)
            self.reason = reason or "probe_failed"
            self.state = "open"
            return False
        self.good_probes += 1
        if self.good_probes < 2:
            self.state = "open"
            self.due = now + self._jittered_delay(self.confirmation_delay)
            return False
        self.state = "closed"
        self.generation += 1
        self.due = 0.0
        self.delay = self.initial_delay
        self.reason = None
        self.ramp_until = now + self.ramp_seconds
        self.next_dispatch = now
        return True

    def dispatch_delay(self, generation):
        """Soft-start the first 30s: at most four new requests per second."""
        self.admit(generation)
        now = self.clock()
        if now >= self.ramp_until:
            return 0.0
        start = max(now, self.next_dispatch)
        self.next_dispatch = start + 0.25
        return start - now

    def snapshot(self):
        now = self.clock()
        return {
            "state": "recovering" if self.available() and now < self.ramp_until else self.state,
            "available": self.available(),
            "reason": self.reason,
            "retryInSeconds": max(0, math.ceil(self.due - now)) if not self.available() else 0,
            "successfulProbes": self.good_probes,
            "suppressedRequests": self.suppressed,
        }


def supabase_outage_reason(status, raw):
    """Business/validation errors do not suspend unrelated orders."""
    if status in (401, 408, 429) or status >= 500:
        return "http_" + str(status)
    try:
        body = json.loads(raw)
        code = str(body.get("code", "")) if isinstance(body, dict) else ""
    except (ValueError, TypeError):
        code = ""
    if code in {"57014", "53300", "57P01", "57P02", "57P03", "58030",
                "PGRST000", "PGRST001", "PGRST002", "PGRST003"} or code.startswith("08"):
        return "postgres_" + code
    return None
