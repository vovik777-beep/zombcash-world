"""Single-process fail-closed Supabase circuit (no mutation replay)."""
import json
import math
import time


class SupabaseCircuit:
    def __init__(self, *, clock=time.monotonic, initial_delay=60.0,
                 max_delay=600.0, confirmation_delay=15.0, ramp_seconds=30.0):
        self.clock = clock
        self.initial_delay = initial_delay
        self.max_delay = max_delay
        self.confirmation_delay = confirmation_delay
        self.ramp_seconds = ramp_seconds
        self.generation = 0
        self.state = "closed"
        self.due = 0.0
        self.delay = initial_delay
        self.good_probes = 0
        self.reason = None
        self.suppressed = 0
        self.ramp_until = 0.0
        self.next_dispatch = 0.0
        self.startup_probe_required = False

    def require_initial_probe(self):
        """After restart verify one DB round-trip before running any workload."""
        if self.fail("startup_health_check", self.generation):
            self.startup_probe_required = True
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
        self.due = self.clock() + self.delay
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
            self.startup_probe_required = False
            self.good_probes = 0
            self.delay = min(self.max_delay, self.delay * 2)
            self.due = now + self.delay
            self.reason = reason or "probe_failed"
            self.state = "open"
            return False
        if self.startup_probe_required:
            # A successful startup health RPC is sufficient. Keep the stricter
            # two-probe confirmation for recovery from a real runtime outage.
            self.startup_probe_required = False
            self.state = "closed"
            self.generation += 1
            self.good_probes = 0
            self.due = 0.0
            self.delay = self.initial_delay
            self.reason = None
            self.ramp_until = now + self.ramp_seconds
            self.next_dispatch = now
            return True
        self.good_probes += 1
        if self.good_probes < 2:
            self.state = "open"
            self.due = now + self.confirmation_delay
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


def supabase_hard_outage_reason(status, raw):
    """Global circuit only for definitive unavailability, not query slowness.

    57014, rate limits, and business rejections must never suppress SELL or
    unrelated requests. 53100 is PostgreSQL disk_full; 25006 is read_only.
    """
    try:
        body = json.loads(raw)
        code = str(body.get("code", "")) if isinstance(body, dict) else ""
    except (ValueError, TypeError):
        code = ""
    if code in {"53100", "25006", "57P01", "57P02", "57P03", "58030",
                "PGRST000", "PGRST001", "PGRST002"} or code.startswith("08"):
        return "postgres_" + code
    if status == 503 and not code:
        return "http_503"
    return None
