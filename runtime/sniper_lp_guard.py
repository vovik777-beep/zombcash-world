"""Non-blocking, bounded LP ownership checks for non-curve Live BUYs.

RugCheck reports are indexed/cached, not proof of future lock status.
UNKNOWN is never considered locked. Ordinary Pump curve buys and all SELLs
are outside this filter. No HTTP request is awaited by the execution path.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass

from aiohttp import ClientSession, ClientTimeout

log = logging.getLogger(__name__)

MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


def is_pumpfun_mint(mint):
    """Recognize canonical Pump.fun vanity mints for the narrow RugCheck exemption."""
    return isinstance(mint, str) and len(mint) >= 36 and mint.endswith("pump")
URL = "https://api.rugcheck.xyz/v1/tokens/{}/report"
# Public API is documented at 1 request/s. Keep a margin, even on retries.
REQUEST_INTERVAL = 1.1
QUEUE_LIMIT = 24
WARM_LIMIT = 6
CONVENTIONAL_DEX = frozenset({"raydium", "orca", "meteora", "pumpswap", "pump-amm"})
CACHE_LIMIT = 2048
QUEUE_MAX_AGE = 20.0
LOCKED_TTL = 45.0
UNLOCKED_TTL = 60.0
UNKNOWN_TTL = 15.0
MAX_RESPONSE_BYTES = 2_000_000
_CURVE_TYPES = {"pump", "pumpfun", "pumpfunbondingcurve", "pumpbondingcurve"}
CURVE = "curve"
LOCKED = "locked"
UNLOCKED = "unlocked"
UNKNOWN = "unverified"
PENDING = "pending"


def _address(value):
    return value if isinstance(value, str) and MINT_RE.fullmatch(value) else None


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _market_type(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


@dataclass(frozen=True)
class Report:
    status: str
    locked_pools: frozenset[str] = frozenset()
    reason: str = "unspecified"


def parse_report(payload, mint):
    """Check each reported conventional pool for the exact mint.

    No missing fields, zero-supply placeholders or incomplete report qualify
    as locked. Even a small known unlocked portion is rejected by the filter.
    """
    if not isinstance(payload, dict):
        return Report(UNKNOWN, reason="payload_invalid")
    if payload.get("mint") != mint:
        return Report(UNKNOWN, reason="mint_mismatch")
    if "markets" not in payload:
        return Report(UNKNOWN, reason="markets_missing")
    markets = payload.get("markets")
    if not isinstance(markets, list):
        return Report(UNKNOWN, reason="markets_invalid")
    if not markets:
        return Report(UNKNOWN, reason="markets_empty")
    statuses = {}
    incomplete = False
    curve_markets = 0
    reasons = set()
    for market in markets:
        if not isinstance(market, dict):
            incomplete = True
            reasons.add("market_invalid")
            continue
        if _market_type(market.get("marketType")) in _CURVE_TYPES:
            curve_markets += 1
            continue
        lp = market.get("lp")
        address = _address(market.get("pubkey"))
        if not address:
            incomplete = True
            reasons.add("pool_address_missing")
            continue
        if not isinstance(lp, dict):
            incomplete = True
            reasons.add("lp_data_missing")
            continue
        base = _address(lp.get("baseMint"))
        quote = _address(lp.get("quoteMint"))
        if not base or not quote or base == quote or mint not in (base, quote):
            incomplete = True
            reasons.add("pool_mints_invalid")
            continue
        pct = _number(lp.get("lpLockedPct"))
        unlocked = _number(lp.get("lpUnlocked"))
        supply = _number(lp.get("lpTotalSupply"))
        # Some reports use a zero-supply placeholder for unsupported markets.
        # Do not turn it into a verified result, even if percentage says 100.
        if supply is not None and supply <= 0:
            incomplete = True
            reasons.add("lp_supply_zero")
            continue
        if pct is None or not 0 <= pct <= 100 or (unlocked is not None and unlocked < 0):
            incomplete = True
            reasons.add("lp_fields_invalid")
            continue
        status = UNLOCKED if pct < 100 or (unlocked is not None and unlocked > 0) else LOCKED
        previous = statuses.get(address)
        if previous == UNLOCKED or status == UNLOCKED:
            statuses[address] = UNLOCKED
        else:
            statuses[address] = LOCKED
    if UNLOCKED in statuses.values():
        return Report(UNLOCKED, reason="pool_unlocked")
    if incomplete or not statuses:
        if not incomplete and not statuses and curve_markets:
            reason = "curve_only_markets"
        else:
            reason = ",".join(sorted(reasons)) if reasons else "no_verifiable_conventional_pool"
        return Report(UNKNOWN, reason=reason)
    return Report(LOCKED, frozenset(statuses))


class RateLimited(Exception):
    def __init__(self, status=None):
        self.status = status
        super().__init__(f"rugcheck_rate_limited_{status or 'unknown'}")


class ProviderHTTPError(Exception):
    def __init__(self, status):
        self.status = int(status)
        super().__init__(f"rugcheck_http_{self.status}")


async def _fetch_report(mint):
    # Optional existing API key; no wallet signature, no paid request refresh.
    headers = {"Accept": "application/json"}
    api_key = os.getenv("RUGCHECK_API_KEY", "").strip()
    if api_key:
        headers["X-API-KEY"] = api_key
    async with ClientSession(timeout=ClientTimeout(total=2.5, connect=1.0)) as session:
        async with session.get(URL.format(mint), headers=headers, allow_redirects=False) as response:
            if response.status in (429, 401, 403, 503):
                # Avoid a repeated burst on upstream throttling/denial/maintenance.
                raise RateLimited(response.status)
            if response.status != 200:
                raise ProviderHTTPError(response.status)
            body = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                body.extend(chunk)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise ValueError("rugcheck_response_too_large")
            return json.loads(body)


class LPGuard:
    def __init__(self, fetch=_fetch_report, clock=time.monotonic, interval=REQUEST_INTERVAL):
        self.fetch = fetch
        self.clock = clock
        self.interval = interval
        self.cache = OrderedDict()
        self.queue = OrderedDict()
        self.warm_queue = OrderedDict()
        self.in_flight = None
        self.task = None
        self.next_request_at = 0.0
        self.backoff_until = 0.0
        self.counts = Counter()

    def _cached(self, mint):
        row = self.cache.get(mint)
        if row is None:
            return None
        expires, result = row
        if expires <= self.clock():
            self.cache.pop(mint, None)
            return None
        self.cache.move_to_end(mint)
        return result

    def _save(self, mint, result):
        ttl = {LOCKED: LOCKED_TTL, UNLOCKED: UNLOCKED_TTL}.get(result.status, UNKNOWN_TTL)
        self.cache[mint] = (self.clock() + ttl, result)
        self.cache.move_to_end(mint)
        while len(self.cache) > CACHE_LIMIT:
            self.cache.popitem(last=False)
        self.counts[result.status] += 1

    def prewarm(self, mint, dex_id, pair_address):
        """Discovery only: eligible, identified conventional pairs; lower priority."""
        # Pump.fun mints are exempt regardless of the discovery DEX/route label.
        if is_pumpfun_mint(mint):
            return False
        if not _address(mint) or not _address(pair_address) or str(dex_id).lower() not in CONVENTIONAL_DEX:
            return False
        if self._cached(mint) is not None or mint == self.in_flight or mint in self.queue or mint in self.warm_queue:
            return False
        if self.clock() < self.backoff_until or len(self.warm_queue) >= WARM_LIMIT or len(self.queue) + len(self.warm_queue) >= QUEUE_LIMIT:
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        self.warm_queue[mint] = self.clock()
        self.counts["prewarm_queued"] += 1
        self._start(loop)
        return True

    def _start(self, loop):
        if self.task is None or self.task.done():
            self.task = loop.create_task(self._drain(), name="sniper-lp-background")

    def record_entry_skip(self, status):
        """Counts entry-gate decisions, not unique mints or submitted orders."""
        if status in (UNLOCKED, UNKNOWN, PENDING, "route_unverified"):
            self.counts["entry_skipped_" + status] += 1
        elif status == "pending_second_check_bypass":
            self.counts["pending_second_check_bypass"] += 1

    def check(self, mint, *, enqueue=True):
        """O(1) cached decision. A miss queues background work and returns."""
        # Treat the explicit Pump.fun exemption as pass-through, not UNKNOWN.
        if is_pumpfun_mint(mint):
            return LOCKED
        if not _address(mint):
            return UNKNOWN
        result = self._cached(mint)
        if result is not None:
            return result.status
        if mint == self.in_flight or mint in self.queue:
            return PENDING
        if mint in self.warm_queue:
            if enqueue:
                self.queue[mint] = self.warm_queue.pop(mint)
                self.counts["prewarm_promoted"] += 1
            return PENDING
        if not enqueue or self.clock() < self.backoff_until:
            return UNKNOWN
        # Real entry requests may displace speculative work, never vice versa.
        if len(self.queue) + len(self.warm_queue) >= QUEUE_LIMIT and self.warm_queue:
            self.warm_queue.popitem(last=False)
            self.counts["prewarm_evicted"] += 1
        if len(self.queue) >= QUEUE_LIMIT:
            self.counts["queue_full"] += 1
            return UNKNOWN
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return UNKNOWN
        self.queue[mint] = self.clock()
        self._start(loop)
        return PENDING

    async def wait_for_pending(self, mint, *, timeout=3.2):
        """Wait for the queued RugCheck report; never turn a completed failure into PENDING.

        The caller may perform its one permitted second decision after this wait.
        PENDING is retained only while the same mint is genuinely queued/in flight.
        """
        if is_pumpfun_mint(mint):
            return LOCKED
        deadline = self.clock() + max(0.0, float(timeout))
        while True:
            result = self._cached(mint)
            if result is not None:
                return result.status
            if mint not in self.queue and mint not in self.warm_queue and mint != self.in_flight:
                return UNKNOWN
            remaining = deadline - self.clock()
            if remaining <= 0:
                return PENDING
            await asyncio.sleep(min(0.05, remaining))

    def route_status(self, mint, order):
        """The final Jupiter quote must use a verified pool involving the mint.

        Reports may omit small/unsupported venues, so an unknown ammKey must
        never inherit the status of an unrelated verified pool.
        """
        if is_pumpfun_mint(mint):
            return LOCKED
        result = self._cached(mint)
        if result is None:
            return self.check(mint)
        if result.status != LOCKED:
            return result.status
        route = order.get("routePlan") if isinstance(order, dict) else None
        if not isinstance(route, list) or not route:
            return UNKNOWN
        legs = []
        for step in route:
            info = step.get("swapInfo") if isinstance(step, dict) else None
            if not isinstance(info, dict):
                return UNKNOWN
            source, target = _address(info.get("inputMint")), _address(info.get("outputMint"))
            if not source or not target:
                return UNKNOWN
            if mint in (source, target):
                legs.append(_address(info.get("ammKey")))
        if not legs or any(pool not in result.locked_pools for pool in legs):
            return UNKNOWN
        return LOCKED

    async def _drain(self):
        try:
            while self.queue or self.warm_queue:
                # Choose the next job *after* rate-limited sleep, so a live
                # candidate arriving during the sleep outranks speculative work.
                wait = max(0.0, self.next_request_at - self.clock(), self.backoff_until - self.clock())
                now = self.clock()
                for queue in (self.queue, self.warm_queue):
                    while queue:
                        first = next(iter(queue))
                        if now + wait - queue[first] <= QUEUE_MAX_AGE:
                            break
                        queue.popitem(last=False)
                        self.counts["expired"] += 1
                if not self.queue and not self.warm_queue:
                    break
                if wait:
                    await asyncio.sleep(wait)
                queue = self.queue if self.queue else self.warm_queue
                if not queue:
                    continue
                mint, queued_at = queue.popitem(last=False)
                if self.clock() - queued_at > QUEUE_MAX_AGE:
                    self.counts["expired"] += 1
                    continue
                # Defensive drain-time check prevents stale/legacy queued Pump.fun
                # work from reaching RugCheck after the exemption is applied.
                if is_pumpfun_mint(mint):
                    self.counts["pumpfun_skipped_queued"] += 1
                    continue
                self.in_flight = mint
                if queue is self.warm_queue:
                    self.counts["prewarm_requests"] += 1
                self.next_request_at = self.clock() + self.interval
                self.counts["requests"] += 1
                try:
                    payload = await self.fetch(mint)
                    result = parse_report(payload, mint)
                except RateLimited as exc:
                    self.backoff_until = self.clock() + 60.0
                    self.counts["provider_backoff"] += 1
                    result = Report(UNKNOWN, reason=f"http_status_{exc.status}" if exc.status else "provider_rate_limited")
                except ProviderHTTPError as exc:
                    reason = f"http_status_{exc.status}"
                    self.counts["provider_errors"] += 1
                    result = Report(UNKNOWN, reason=reason)
                except asyncio.CancelledError:
                    raise
                except json.JSONDecodeError:
                    self.counts["provider_errors"] += 1
                    result = Report(UNKNOWN, reason="json_invalid")
                except asyncio.TimeoutError:
                    self.counts["provider_errors"] += 1
                    result = Report(UNKNOWN, reason="request_timeout")
                except Exception as exc:
                    self.counts["provider_errors"] += 1
                    result = Report(UNKNOWN, reason=f"provider_error_{type(exc).__name__.lower()}")
                if result.status == UNKNOWN:
                    reason_key = "unknown_reason_" + result.reason
                    self.counts[reason_key] += 1
                    log.warning("[Sniper][LPGuard] report_unverified mint=%s reason=%s", mint, result.reason)
                self._save(mint, result)
                self.in_flight = None
        finally:
            self.in_flight = None
            self.task = None

    def cached_reason(self, mint):
        """Return the reason attached to a cached report, without triggering I/O."""
        result = self._cached(mint)
        return result.reason if result is not None else "cache_miss"

    def snapshot(self):
        return {
            "cache": len(self.cache), "queued": len(self.queue) + len(self.warm_queue),
            "prewarm_pending": len(self.warm_queue), "entry_pending": len(self.queue),
            "entry_skipped_unlocked": self.counts["entry_skipped_unlocked"],
            "entry_skipped_unverified": self.counts["entry_skipped_unverified"],
            "entry_skipped_pending": self.counts["entry_skipped_pending"],
            "entry_skipped_route_unverified": self.counts["entry_skipped_route_unverified"],
            "pending_second_check_bypass": self.counts["pending_second_check_bypass"],
            "active": int(self.in_flight is not None),
            "backoff_seconds": max(0, round(self.backoff_until - self.clock())),
            **dict(self.counts),
        }


LP_GUARD = LPGuard()
