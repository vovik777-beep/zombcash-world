"""Passive, process-local rug risk detection from the existing feeds.

No requests, timers, writes, subscriptions, or per-trade logging. Missing
evidence is UNKNOWN (not a safety verdict). Price drops alone are not LP proof.
"""
from __future__ import annotations

from collections import OrderedDict, Counter
from dataclasses import dataclass, field
import math
import re
import time

_ADDRESS = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
MAX_MINTS = 4096
TRADE_WINDOW_MS = 15_000
PAIR_WINDOW_MS = 180_000
MAX_TRADE_LAG_MS = 25_000
DUMP_BLOCK_MS = 60_000
DRAIN_BLOCK_MS = 180_000


def _address(value):
    return value if isinstance(value, str) and _ADDRESS.fullmatch(value) else None


def _number(value, *, zero=False):
    if value is None or isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return n if math.isfinite(n) and (n >= 0 if zero else n > 0) else None


@dataclass(slots=True)
class _Mint:
    creator: str | None = None
    creator_conflict: bool = False
    # Per-feed prices; never compare average execution prices to another
    # provider's reserve-based marks or to USD estimates.
    trades: dict = field(default_factory=dict)
    pair: tuple | None = None
    reason: str | None = None
    risk_until: int = 0


class RugGuard:
    def __init__(self, capacity=MAX_MINTS, clock=None):
        self.capacity = max(1, int(capacity))
        self.clock = clock or (lambda: int(time.time() * 1000))
        self.mints = OrderedDict()
        self.counts = Counter()

    def _state(self, mint):
        state = self.mints.get(mint)
        if state is None:
            state = _Mint()
            self.mints[mint] = state
            if len(self.mints) > self.capacity:
                self.mints.popitem(last=False)
        else:
            self.mints.move_to_end(mint)
        return state

    def _flag(self, state, reason, until):
        # A shorter dump signal must never shorten an outstanding drain alert.
        if until > state.risk_until:
            state.reason, state.risk_until = reason, until
            self.counts[reason] += 1

    def observe_launch(self, event):
        if not isinstance(event, dict) or event.get("eventType") not in ("create", "new_token"):
            return
        mint, creator = _address(event.get("mint")), _address(event.get("creator"))
        if not mint or not creator:
            return
        state = self._state(mint)
        if state.creator and state.creator != creator:
            # Don't guess the creator from a migration, trade or conflicting feed.
            state.creator_conflict = True
        elif not state.creator_conflict:
            state.creator = creator

    def observe_trade(self, event, source=None):
        if not isinstance(event, dict):
            return
        mint = _address(event.get("mint"))
        side, source = event.get("side"), source or event.get("source")
        signature = event.get("signature")
        if not mint or side not in ("buy", "sell") or source not in ("shrine", "pumpportal", "pumpdev", "helius") or not isinstance(signature, str) or not signature:
            return
        stamp = _number(event.get("eventAt"))
        sol, tokens = _number(event.get("solAmount")), _number(event.get("tokenAmount"))
        now = self.clock()
        if stamp is None or sol is None or tokens is None or not now - MAX_TRADE_LAG_MS <= stamp <= now + 5_000:
            return
        stamp = int(stamp)
        price = sol / tokens
        if not math.isfinite(price) or price <= 0:
            return
        state = self._state(mint)
        before = state.trades.get(source)
        if before is not None:
            last_stamp, last_sig, peak_at, peak = before
            # Reject out-of-order, replayed and ambiguous equal-time updates.
            if stamp <= last_stamp or signature == last_sig:
                return
            if stamp - peak_at > TRADE_WINDOW_MS:
                peak_at, peak = stamp, price
        else:
            peak_at, peak = stamp, price
        creator_sell = (not state.creator_conflict and state.creator is not None
                        and state.creator == event.get("trader"))
        if side == "sell" and stamp > peak_at:
            # Require material real trade size AND price collapse; no penalty
            # for ordinary developer sells or a tiny misleading print.
            if creator_sell and sol >= 0.25 and price <= peak * 0.75:
                self._flag(state, "creator_dump", min(now, stamp) + DUMP_BLOCK_MS)
            elif sol >= 0.5 and price <= peak * 0.50:
                self._flag(state, "market_dump", min(now, stamp) + DUMP_BLOCK_MS)
        if price >= peak:
            peak_at, peak = stamp, price
        state.trades[source] = (stamp, signature[:128], peak_at, peak)
        self.counts["trades_observed"] += 1

    def observe_pairs(self, pairs, mint):
        """Use only actual base/quote quantities of the most liquid observed pair.
        No virtual bonding-curve reserves, aggregate USD drops, or missing fields.
        """
        if not _address(mint) or not isinstance(pairs, list):
            return
        best = None
        for pair in pairs:
            if not isinstance(pair, dict) or pair.get("chainId") != "solana":
                continue
            base, quote, liq = pair.get("baseToken"), pair.get("quoteToken"), pair.get("liquidity")
            if not all(isinstance(x, dict) for x in (base, quote, liq)):
                continue
            ba, qa, pool = _address(base.get("address")), _address(quote.get("address")), _address(pair.get("pairAddress"))
            if not ba or not qa or not pool or ba == qa or mint not in (ba, qa):
                continue
            usd = _number(liq.get("usd"), zero=True)
            if usd is None:
                continue
            a, b = _number(liq.get("base"), zero=True), _number(liq.get("quote"), zero=True)
            # Select the most liquid pool even if its real reserves are absent.
            # Don't accidentally mark a tiny secondary pool as the main market.
            candidate = (usd, pool, ba, qa, a, b)
            if best is None or candidate[:2] > best[:2]:
                best = candidate
        if best is None:
            return  # API no-pair/timeout is not a withdrawal.
        usd, pool, ba, qa, a, b = best
        if a is None or b is None:
            return
        now = self.clock()
        state = self._state(mint)
        previous = state.pair
        # DEX snapshot is indexed data, not finalized on-chain LP ownership.
        # Both sides must lose >=70% of their native units, in the same pool,
        # with a previously meaningful ($500+) liquidity baseline.
        if previous:
            prev_at, prev_pool, prev_ba, prev_qa, prev_a, prev_b, prev_usd = previous
            if (0 < now - prev_at <= PAIR_WINDOW_MS
                    and (pool, ba, qa) == (prev_pool, prev_ba, prev_qa)
                    and prev_usd >= 500 and prev_a > 0 and prev_b > 0
                    and a <= prev_a * 0.30 and b <= prev_b * 0.30):
                self._flag(state, "liquidity_drain", now + DRAIN_BLOCK_MS)
        state.pair = (now, pool, ba, qa, a, b, usd)
        self.counts["pairs_observed"] += 1

    def reason(self, mint):
        state = self.mints.get(mint)
        if state is not None and state.risk_until > self.clock():
            return state.reason
        return None

    def snapshot(self):
        return {"tracked_mints": len(self.mints), "max_mints": self.capacity, **self.counts}


RUG_GUARD = RugGuard()
