from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
import zlib
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from aiohttp import ClientConnectionError, ClientSession, ClientTimeout, WSMsgType
from smart_money_neon_ingest import enqueue_smart_money_trade
from sniper_signal_capture import wake_exit_for_persisted_sells

log = logging.getLogger("zombcash.sniper.shrine")
SOL_MINT = "So11111111111111111111111111111111111111112"
MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
SHRINE_MAX_ACTIVE_SUBSCRIPTIONS = 50
SHRINE_PENDING_LAUNCH_QUEUE_LIMIT = 25
# Reserve most free Shrine slots for newly discovered launches; old Paper positions
# are already covered by the independent price-mark/watchdog workers.
SHRINE_MAX_PAPER_POSITION_SUBSCRIPTIONS = 5
SHRINE_SUBSCRIPTION_TTL_SECONDS = 30
SHRINE_QUIET_SUBSCRIPTION_TTL_SECONDS = 30
PAPER_SUBSCRIPTION_REFRESH_SECONDS = 30
SHRINE_METADATA_MIN_INTERVAL_SECONDS = 6.0
SHRINE_METADATA_429_COOLDOWN_SECONDS = 30.0
SHRINE_METADATA_ERROR_COOLDOWN_SECONDS = 10.0
SHRINE_TRADE_LANES = 4
SHRINE_TRADE_LANE_CAPACITY = 128
# Drain only already-queued events; the first event never waits for a batch.
SHRINE_TRADE_BATCH_SIZE = 16


def _shrine_database_available(supabase_request):
    return getattr(supabase_request, "db_available", lambda: True)()


def _shrine_record_db_pause(feed_state, count=1):
    # The circuit owns health probing. Explicitly count missed events, not
    # thousands of misleading per-event RuntimeError log lines.
    feed_state["shrineTradeDbPausedDrops"] = int(feed_state.get("shrineTradeDbPausedDrops", 0)) + count


SHRINE_QUOTE_FAILURE_COOLDOWN = 5.0

SHRINE_SOCKET_SHARDS = 1
SHRINE_LAUNCH_CACHE_LIMIT = 2048
SHRINE_LAUNCH_SUBSCRIPTION_RESERVE = 1
SHRINE_LAUNCH_PREEMPT_MIN_AGE_SECONDS = 30
SHRINE_LAUNCH_PREEMPT_QUIET_SECONDS = 5
SHRINE_MARKET_STALE_SECONDS = 60
# Shrine's documented free new-token stream covers every launchpad and AMM venue.
SHRINE_NEW_TOKEN_PROTOCOLS = ("PUMPFUN", "PUMPSWAP", "METEORA", "RAYDIUM", "ORCA", "BONK", "STONKFUN")
SHRINE_LAUNCHPAD_CREATE_PROTOCOLS = frozenset({"PUMPFUN", "METEORA_DBC", "BONK", "STONKFUN"})
SHRINE_POOL_CREATE_PROTOCOLS = frozenset({"PUMPSWAP", "METEORA", "RAYDIUM", "ORCA"})


def shrine_market_stream_stale(now, last_fresh_trade, active_count, subscriptions_since_fresh):
    """Detect a live transport that has stopped producing timely market trades."""
    return (
        now - last_fresh_trade >= SHRINE_MARKET_STALE_SECONDS
        and active_count > 0
        and (active_count >= 4 or subscriptions_since_fresh >= 8)
    )


def shrine_socket_shard_index(mint, shard_count=SHRINE_SOCKET_SHARDS):
    """Stable mint partition: each mint is subscribed on exactly one Shrine socket."""
    return zlib.crc32(str(mint or "").encode("utf-8")) % max(1, int(shard_count))


async def aggregate_shrine_feed_states(shard_states, feed_state, interval=1.0):
    """Aggregate isolated socket state for the existing API health response."""
    additive = ("shrineNewTokenObservations", "shrineLaunchpadCreates", "shrinePoolCreates", "shrineLaunchObservationPersistErrors", "shrineLaunchObservationDrops", "shrineTradeEventsSeen", "shrineTradeDbPausedDrops", "shrineTradePersistErrors", "shrineTradeQueueDrops", "shrineTradeQueueExpired", "shrineTradeQueueDeferred", "shrineTradeSubscriptionsSent", "shrineTradeInvalidEvents", "shrineTradeLaneBackpressure", "shrineTradeLaneErrors", "shrineTradeLaneDisconnectPending", "shrineTradePendingQuoteRetries", "shrineTradePendingQuoteDrops", "shrineTradeSubscriptionErrors", "shrineTradeQuoteLookupFailures", "shrineTradeMetadataRateLimited", "shrineTradeMarketCapPresent", "shrineTradeMarketCapMissing", "shrineTradeBatchRequests", "shrineTradeBatchEvents", "shrineTradeBatchFallbacks", "shrineNewTokensDiscovered", "shrineLaunchPersistErrors", "shrineTradeQuietPreemptions", "shrineTradeStaleReconnects", "shrineTradeFresh15", "shrineTradeLate15", "shrineTradeTimestampMissing", "shrineTradeFutureTimestamp", "tradesReceived")
    latest = ("shrineTradeLastEventAt", "shrineTradeLastSubscriptionAt", "lastTradeAt", "shrineTradeLastError", "shrineTradeLastEventMint", "shrineTradeLastSubscriptionMint", "shrineTradeLastInvalidReason", "shrineTradeLastInvalidContext", "shrineTradeLastSubscriptionError", "shrineTradeLastQuoteLookupError")
    while True:
        states = list(shard_states)
        connected = any(bool(s.get("shrineTradeConnected")) for s in states)
        feed_state["shrineTradeConnected"] = connected
        feed_state["shrineTradeSubscriptions"] = sum(int(s.get("shrineTradeSubscriptions", 0) or 0) for s in states)
        feed_state["shrineTradeLaneDepth"] = sum(int(s.get("shrineTradeLaneDepth", 0) or 0) for s in states)
        feed_state["shrineTradeStatus"] = "connected_free" if connected else ("reconnecting" if any(s.get("shrineTradeStatus") == "reconnecting" for s in states) else "waiting")
        for key in additive:
            feed_state[key] = sum(int(s.get(key, 0) or 0) for s in states)
        for key in latest:
            values = [(s.get(key), s.get("shrineTradeLastEventAt", 0) or 0) for s in states if s.get(key) is not None]
            if values:
                feed_state[key] = max(values, key=lambda item: item[1])[0]
        for key in ("shrineTradeIngressLagEwmaMs", "shrineTradeQueueDelayEwmaMs", "shrineTradePersistEwmaMs", "shrineTradeQuoteWaitEwmaMs", "shrineTradeBackpressureEwmaMs"):
            values = [float(s[key]) for s in states if isinstance(s.get(key), (int, float))]
            if values:
                feed_state[key] = round(sum(values) / len(values), 1)
        for key in ("shrineTradeIngressLagLastMs", "shrineTradeQueueDelayLastMs", "shrineTradePersistLastMs", "shrineTradeQuoteWaitLastMs", "shrineTradeBackpressureLastMs"):
            values = [int(s[key]) for s in states if isinstance(s.get(key), (int, float))]
            if values:
                feed_state[key] = max(values)
        for key in ("shrineSolUsdPrice", "shrineSolUsdPriceAt", "shrinePumpUsdPrice", "shrinePumpUsdPriceAt"):
            values = [s.get(key) for s in states if s.get(key) is not None]
            if values:
                feed_state[key] = values[-1]
        await asyncio.sleep(max(0.25, float(interval)))



def shrine_trade_lane_index(mint, lane_count=SHRINE_TRADE_LANES):
    """A mint always uses the same FIFO lane; unrelated mints can progress independently."""
    return zlib.crc32(str(mint or "").encode("utf-8")) % lane_count


def observe_shrine_timing(feed_state, metric, milliseconds):
    value = max(0, int(milliseconds))
    feed_state[metric + "LastMs"] = value
    previous = feed_state.get(metric + "EwmaMs")
    feed_state[metric + "EwmaMs"] = round(value if previous is None else previous * 0.9 + value * 0.1, 1)


def shrine_ingress_freshness_key(lag_ms):
    if lag_ms is None or not math.isfinite(lag_ms):
        return "shrineTradeTimestampMissing"
    if lag_ms < -5000:
        return "shrineTradeFutureTimestamp"
    return "shrineTradeFresh15" if lag_ms <= 15000 else "shrineTradeLate15"


async def shrine_trade_lane(queue, handler, feed_state, all_queues=None, *, batch_handler=None):
    """Bounded FIFO consumer; batch only backlog already waiting, never delay a first tick."""
    while True:
        entries = [await queue.get()]
        if batch_handler is not None:
            # Drain only existing backlog, never wait for a future event.
            while len(entries) < SHRINE_TRADE_BATCH_SIZE:
                try:
                    entries.append(queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
        if all_queues is not None:
            feed_state["shrineTradeLaneDepth"] = sum(q.qsize() for q in all_queues)
        try:
            for _, received_mono in entries:
                observe_shrine_timing(feed_state, "shrineTradeQueueDelay", (time.monotonic() - received_mono) * 1000)
            if len(entries) > 1:
                await batch_handler([payload for payload, _ in entries])
            else:
                await handler(entries[0][0])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            feed_state["shrineTradeLaneErrors"] = int(feed_state.get("shrineTradeLaneErrors", 0)) + 1
            log.warning("[Sniper] Shrine trade lane failed (%s)", type(exc).__name__)
        finally:
            for _ in entries:
                queue.task_done()


def enqueue_fresh_launch_mint(queue, mint, queued_at_ms, feed_state):
    """Keep launch subscriptions fresh by evicting the oldest queued mint on overflow."""
    if not MINT_RE.fullmatch(str(mint or "")):
        return False
    # Multiple launch providers may announce the exact same mint. A
    # duplicate must not evict an unrelated first-buy subscription.
    queued = []
    duplicate = False
    while True:
        try:
            item = queue.get_nowait()
        except asyncio.QueueEmpty:
            break
        queue.task_done()
        queued.append(item)
        duplicate = duplicate or item[0] == mint
    for item in queued:
        queue.put_nowait(item)
    if duplicate:
        return True
    if queue.full():
        try:
            queue.get_nowait()
            queue.task_done()
        except asyncio.QueueEmpty:
            pass
        else:
            feed_state["shrineTradeQueueDrops"] = int(
                feed_state.get("shrineTradeQueueDrops", 0)
            ) + 1
    try:
        queue.put_nowait((mint, queued_at_ms))
        return True
    except asyncio.QueueFull:
        feed_state["shrineTradeQueueDrops"] = int(
            feed_state.get("shrineTradeQueueDrops", 0)
        ) + 1
        return False


def take_shrine_subscription(mint_queue, paper_mint_queue, dex_mint_queue=None):
    """Fresh launches first, then DEX signals, then Paper subscriptions."""
    for queue in (mint_queue, dex_mint_queue, paper_mint_queue):
        if queue is None:
            continue
        try:
            return queue, queue.get_nowait()
        except asyncio.QueueEmpty:
            continue
    return None


def shrine_metadata_retry_delay(retry_after=None):
    """Return a bounded retry delay for Shrine metadata HTTP 429 responses."""
    try:
        delay = float(retry_after)
    except (TypeError, ValueError):
        delay = 5.0
    if not math.isfinite(delay):
        delay = 5.0
    return min(30.0, max(1.0, delay))


def shrine_metadata_retry_allowed(mint, now, retry_after_by_mint):
    """Suppress repeated metadata calls for a mint while its cooldown is active."""
    return float(now) >= float(retry_after_by_mint.get(str(mint), 0.0) or 0.0)


def shrine_metadata_cooldown_seconds(error, retry_delay=None):
    """Apply a longer per-mint cooldown after provider throttling."""
    if "429" in str(error):
        return max(SHRINE_METADATA_429_COOLDOWN_SECONDS, float(retry_delay or 0.0))
    return SHRINE_METADATA_ERROR_COOLDOWN_SECONDS


def provider_retry_after_seconds(value, minimum=30.0):
    """Honor the provider's actual Retry-After (seconds or HTTP date)."""
    try:
        delay = float(value)
    except (TypeError, ValueError):
        try:
            date = parsedate_to_datetime(str(value))
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            delay = (date - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            delay = minimum
    return max(float(minimum), delay) if math.isfinite(delay) else float(minimum)


class ShrineMetadataGate:
    """One non-blocking REST admission gate for both sockets and reconnects."""
    def __init__(self):
        self.next_at = 0.0
        self.inflight = False
        self.launch_quotes = {}
        self.sol_usd_cache = {"price": None, "fetched_at": 0.0, "retry_after": 0.0}
        self.sol_usd_lock = asyncio.Lock()

    def available(self, now):
        return not self.inflight and now >= self.next_at

    def try_acquire(self, now):
        if not self.available(now):
            return False
        self.inflight = True
        self.next_at = now + SHRINE_METADATA_MIN_INTERVAL_SECONDS
        return True

    def rate_limited(self, now, retry_after):
        delay = provider_retry_after_seconds(retry_after, SHRINE_METADATA_429_COOLDOWN_SECONDS)
        self.next_at = max(self.next_at, now + delay)
        return delay

    def release(self):
        self.inflight = False

    def remember_launch_quote(self, mint, quote, now):
        # An explicit, known quote from a new-token event is trusted only in
        # the first-minute launch window. Never infer SOL from a mint suffix.
        quote = trusted_shrine_event_quote(quote)
        if MINT_RE.fullmatch(str(mint or "")) and quote:
            remember_shrine_value(self.launch_quotes, mint, (quote, now + 60.0))

    def launch_quote(self, mint, now=None):
        entry = self.launch_quotes.get(mint)
        if entry:
            if (time.monotonic() if now is None else now) < entry[1]:
                return entry[0]
            self.launch_quotes.pop(mint, None)
        return None


def shrine_metadata_needed(payload, quote, supply):
    if quote:
        return False
    if not _positive_finite(payload.get("sol_amount")):
        return True
    # Same-trade SOL and quote amounts convert the provider's market cap
    # without knowing the quote mint. Verified supply is another exact path.
    return not (_positive_finite(supply) or (
        _positive_finite(payload.get("marketcap")) and _positive_finite(payload.get("quote_amount"))
    ))


def shrine_subscription_error_context(payload):
    """Extract bounded, non-secret diagnostics from Shrine error packets."""
    if isinstance(payload, dict):
        source = payload
    elif isinstance(payload, str):
        source = {"message": payload}
    else:
        source = {"payload_type": type(payload).__name__}
    result = {}
    for key in ("mint", "code", "reason", "message", "error", "status", "event"):
        value = source.get(key)
        if value is None:
            continue
        if isinstance(value, (str, int, float, bool)):
            result[key] = str(value)[:160]
        elif isinstance(value, dict):
            nested = {}
            for nested_key in ("code", "reason", "message", "status"):
                nested_value = value.get(nested_key)
                if isinstance(nested_value, (str, int, float, bool)):
                    nested[nested_key] = str(nested_value)[:120]
            if nested:
                result[key] = nested
            else:
                result[key] = "object"
        else:
            result[key] = type(value).__name__
    if "mint" in result and not MINT_RE.fullmatch(result["mint"]):
        result["mint"] = "invalid"
    return result or {"payload_type": type(payload).__name__}


USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
PUMP_MINT = "pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn"
USD_STABLE_QUOTES = {USDC_MINT, USDT_MINT, "USDC", "USDT"}


def trusted_shrine_event_quote(value):
    """Return only exact, protocol-known quote assets supplied by a trade event."""
    quote = str(value or "").strip()
    if quote in {SOL_MINT, "SOL", "WSOL", USDC_MINT, USDT_MINT, PUMP_MINT}:
        return quote
    return None


def _positive_finite(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) and number > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def shrine_market_cap_sol(payload, quote, sol_amount, quote_price=None, total_supply=None, price_sol=None):
    """The documented Shrine marketcap is denominated in the pool's quote token."""
    supply = _positive_finite(total_supply)
    marketcap = _positive_finite(payload.get("marketcap"))
    if marketcap is None and supply and quote_price:
        marketcap = _positive_finite(supply * quote_price)
    if marketcap is not None:
        if quote in {SOL_MINT, "SOL", "WSOL"}:
            return marketcap
        # Explicit SOL and quote amounts from the same trade give the
        # conversion rate, even if the quote mint is omitted.
        quote_amount = _positive_finite(payload.get("quote_amount"))
        if quote_amount is not None and (quote or _positive_finite(payload.get("sol_amount")) is not None):
            converted = _positive_finite(marketcap * sol_amount / quote_amount)
            if converted is not None:
                return converted
    # Live sparse packets may omit both marketcap and price. The already
    # validated SOL/token trade price and verified supply are sufficient.
    # This uses the existing entry gate's executed-price formula; never
    # invent supply or interpret an unconverted quote as SOL.
    actual_price = _positive_finite(price_sol)
    if supply and actual_price:
        return _positive_finite(supply * actual_price)
    return None


def normalize_shrine_new_token(payload, now_ms=None):
    """Normalize every Shrine launch/pool observation without treating AMM pools as token launches."""
    if not isinstance(payload, dict):
        return None
    protocol = str(payload.get("protocol") or "").strip().upper()
    if protocol not in (SHRINE_LAUNCHPAD_CREATE_PROTOCOLS | SHRINE_POOL_CREATE_PROTOCOLS):
        return None
    mint = str(payload.get("mint") or "").strip()
    pool = str(payload.get("pool") or "").strip()
    creator = str(payload.get("creator") or "").strip()
    quote = str(payload.get("quote") or "").strip()
    supply = _positive_finite(payload.get("supply"))
    timestamp = _positive_finite(payload.get("timestamp"))
    if not MINT_RE.fullmatch(mint) or not MINT_RE.fullmatch(pool) or not MINT_RE.fullmatch(quote) or not supply or not timestamp:
        return None
    observed = int(timestamp * 1000 if timestamp < 1_000_000_000_000 else timestamp)
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if not now_ms - 60_000 <= observed <= now_ms + 5_000:
        return None
    decimals = payload.get("decimals")
    try:
        decimals = int(decimals) if decimals is not None else None
    except (TypeError, ValueError, OverflowError):
        decimals = None
    if decimals is not None and not 0 <= decimals <= 18:
        return None
    is_launchpad_create = protocol in SHRINE_LAUNCHPAD_CREATE_PROTOCOLS
    valid_creator = MINT_RE.fullmatch(creator) is not None
    launchpad = str(payload.get("launchpad") or protocol)[:32]
    observation = {
        "mint": mint, "pool": pool, "quote": quote, "supply": supply,
        "protocol": protocol,
        "launchpad": launchpad,
        "observationKind": "launch" if is_launchpad_create else "pool",
        "creator": creator if valid_creator else None,
        "decimals": decimals,
        "name": str(payload.get("name") or "")[:96],
        "symbol": str(payload.get("symbol") or "TOKEN")[:24],
        "uri": str(payload.get("uri") or "")[:512] or None,
        "eventAt": observed,
    }
    launch = None
    # Keep only verified mint-creation protocols eligible for the existing
    # launch observation path. AMM pool creations are recorded separately and
    # never masquerade as a new token or a First Launch candidate.
    if is_launchpad_create and valid_creator:
        launch = {
            "mint": mint, "source": "shrine", "creator": creator,
            "pool": "pump" if protocol == "PUMPFUN" and supply == 1_000_000_000 else pool,
            "name": observation["name"], "symbol": observation["symbol"],
            "uri": observation["uri"], "eventType": "create", "eventAt": observed,
            "launchProtocol": protocol, "launchpad": launchpad,
            "isMayhem": any(payload.get(k) is True for k in ("isMayhem", "mayhem_mode", "mayhemMode")),
        }
    return {
        "mint": mint, "pool": pool, "quote": quote, "supply": supply,
        "protocol": protocol, "observation": observation, "launch": launch,
    }


def remember_shrine_value(cache, mint, value, limit=SHRINE_LAUNCH_CACHE_LIMIT):
    # Bounded insertion-order cache for long-running sockets.
    cache.pop(mint, None)
    cache[mint] = value
    while len(cache) > limit:
        cache.pop(next(iter(cache)))


def parse_shrine_subscription_ack(raw):
    """Decode a Socket.IO ack, retaining the request id for empty error payloads."""
    if not isinstance(raw, str) or not raw.startswith("43"):
        return None
    match = re.fullmatch(r"43(\d+)(\[.*\])", raw)
    if not match:
        return None
    try:
        values = json.loads(match.group(2))
    except (TypeError, ValueError):
        return None
    if not isinstance(values, list) or not values or not isinstance(values[0], dict):
        return None
    return int(match.group(1)), values[0]


def select_shrine_quiet_preemption(active, active_last_trade_at, now, protected=()):
    """Reserve young launches; preempt only old quiet subscriptions not in open positions."""
    choices = [
        (started, mint) for mint, started in active.items()
        if mint not in protected
        and now - started >= SHRINE_LAUNCH_PREEMPT_MIN_AGE_SECONDS
        and now - active_last_trade_at.get(mint, started) >= SHRINE_LAUNCH_PREEMPT_QUIET_SECONDS
    ]
    return min(choices)[1] if choices else None


def normalize_shrine_trade(payload, quote_mint=None, sol_usd_price=None, pump_usd_price=None, quote_usd_price=None, total_supply=None):
    """Map Shrine per-token events to a SOL-denominated shared trade schema."""
    if not isinstance(payload, dict):
        return None
    mint = str(payload.get("mint") or "").strip()
    signature = str(payload.get("signature") or "").strip()
    quote = str(quote_mint or payload.get("quote") or payload.get("quoteMint") or "").strip()
    if not MINT_RE.fullmatch(mint) or not signature:
        return None
    is_buy = payload.get("is_buy")
    if not isinstance(is_buy, bool):
        return None
    try:
        raw_sol_amount = payload.get("sol_amount")
        # Shrine usually supplies sol_amount for stablecoin pools. If omitted,
        # convert only known USD stablecoins using a fresh SOL/USD tick.
        if raw_sol_amount in (None, "") and quote in {SOL_MINT, "SOL", "WSOL"}:
            raw_sol_amount = payload.get("quote_amount")
        if raw_sol_amount in (None, "") and quote in USD_STABLE_QUOTES:
            quote_amount = float(payload.get("quote_amount"))
            sol_usd = float(sol_usd_price)
            if not math.isfinite(sol_usd) or sol_usd <= 0:
                return None
            raw_sol_amount = quote_amount / sol_usd
        # Pump.fun's verified PUMP mint is also used as a quote asset. Convert
        # only this exact mint, using a fresh USD quote and the same fresh SOL/USD
        # tick; never interpret an arbitrary quote token as SOL.
        if raw_sol_amount in (None, "") and quote == PUMP_MINT:
            quote_amount = float(payload.get("quote_amount"))
            pump_usd = float(pump_usd_price)
            sol_usd = float(sol_usd_price)
            if not all(math.isfinite(v) and v > 0 for v in (quote_amount, pump_usd, sol_usd)):
                return None
            raw_sol_amount = quote_amount * pump_usd / sol_usd
        # Other verified SPL quote assets are converted through their live USD
        # market price. Never assume an arbitrary token is worth one SOL or USD.
        if raw_sol_amount in (None, "") and quote not in {SOL_MINT, "SOL", "WSOL"} and quote not in USD_STABLE_QUOTES and quote != PUMP_MINT:
            quote_amount = float(payload.get("quote_amount"))
            quote_usd = float(quote_usd_price)
            sol_usd = float(sol_usd_price)
            if not all(math.isfinite(v) and v > 0 for v in (quote_amount, quote_usd, sol_usd)):
                return None
            raw_sol_amount = quote_amount * quote_usd / sol_usd
        sol_amount = float(raw_sol_amount)
        token_amount = float(payload.get("token_amount"))
        timestamp = float(payload.get("timestamp"))
        raw_price = payload.get("price")
        quote_price = float(raw_price) if raw_price not in (None, "") else None
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) and v > 0 for v in (sol_amount, token_amount, timestamp)):
        return None
    if quote_price is not None and (not math.isfinite(quote_price) or quote_price <= 0):
        return None
    # quote_price is denominated in the pool's quote asset; the persisted price
    # must always be SOL/token, derived from the SOL-denominated trade amount.
    price_sol = sol_amount / token_amount
    if not math.isfinite(price_sol) or price_sol <= 0:
        return None
    return {
        "mint": mint,
        "signature": signature[:128],
        "side": "buy" if is_buy else "sell",
        "solAmount": sol_amount,
        "tokenAmount": token_amount,
        "priceSol": price_sol,
        "marketCapSol": shrine_market_cap_sol(payload, quote, sol_amount, quote_price, total_supply, price_sol),
        "vSolInBondingCurve": None,
        "vTokensInBondingCurve": None,
        "eventAt": int(timestamp * 1000 if timestamp < 1_000_000_000_000 else timestamp),
        "trader": str(payload.get("wallet") or "")[:64] or None,
        "source": "shrine",
    }




def ready_shrine_trade_batch(payloads, quote_mints, supply_by_mint, pending_trades, quote_hint=None):
    """Normalize only network-free events. A slow/uncertain event keeps the prior FIFO path."""
    normalized = []
    for payload in payloads:
        if not isinstance(payload, dict):
            return None
        mint = str(payload.get("mint") or "").strip()
        metadata_quote = quote_mints.get(mint)
        event_quote = trusted_shrine_event_quote(payload.get("quote") or payload.get("quoteMint"))
        quote = metadata_quote or event_quote or (quote_hint(mint) if quote_hint else None)
        if not quote or pending_trades.get(mint):
            return None
        # No external price conversion in the fast batch. Explicit SOL amounts
        # and known SOL-denominated quote_amount use the exact existing normalizer.
        if payload.get("sol_amount") in (None, "") and quote not in {SOL_MINT, "SOL", "WSOL"}:
            return None
        try:
            event = normalize_shrine_trade(payload, quote_mint=quote, total_supply=supply_by_mint.get(mint))
        except (TypeError, ValueError, OverflowError):
            return None
        if not event:
            return None
        normalized.append(event)
    return normalized


def ready_shrine_trade_prefix(payloads, quote_mints, supply_by_mint, pending_trades, quote_hint=None):
    """Return only the contiguous network-free prefix; preserve FIFO at slow events."""
    events = []
    for payload in payloads[:SHRINE_TRADE_BATCH_SIZE]:
        ready = ready_shrine_trade_batch([payload], quote_mints, supply_by_mint, pending_trades, quote_hint)
        if ready is None:
            break
        events.extend(ready)
    return events


async def persist_shrine_trade_batch(events, supabase_request, feed_state):
    """Same idempotent per-event DB function in one bounded RPC transaction."""
    if not 2 <= len(events) <= SHRINE_TRADE_BATCH_SIZE or not _shrine_database_available(supabase_request):
        return False
    feed_state["shrineTradeBatchRequests"] = int(feed_state.get("shrineTradeBatchRequests", 0)) + 1
    started = time.monotonic()
    try:
        response = await supabase_request("POST", "rpc/sniper_trade_upsert_batch", payload={"p_events": events})
        if not isinstance(response, dict) or response.get("accepted") != len(events):
            raise RuntimeError("shrine_batch_response_unavailable")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if not _shrine_database_available(supabase_request):
            # No per-event fallback during circuit backoff.
            feed_state["shrineTradeLastError"] = "database_paused"
            return False
        feed_state["shrineTradeBatchFallbacks"] = int(feed_state.get("shrineTradeBatchFallbacks", 0)) + 1
        feed_state["shrineTradeLastError"] = type(exc).__name__
        # An ambiguous RPC response can safely fall back because the original
        # upsert is signature-idempotent. Do not claim these events were saved.
        log.warning("[Sniper] Shrine batch persistence unavailable (%s); using existing FIFO path", type(exc).__name__)
        return False
    observe_shrine_timing(feed_state, "shrineTradePersist", (time.monotonic() - started) * 1000)
    feed_state["tradesReceived"] = int(feed_state.get("tradesReceived", 0)) + len(events)
    feed_state["shrineTradeBatchEvents"] = int(feed_state.get("shrineTradeBatchEvents", 0)) + len(events)
    known = sum(event.get("marketCapSol") is not None for event in events)
    for key, count in (("shrineTradeMarketCapPresent", known), ("shrineTradeMarketCapMissing", len(events) - known)):
        feed_state[key] = int(feed_state.get(key, 0)) + count
    feed_state["lastTradeAt"] = int(time.time() * 1000)
    feed_state["shrineTradeLastError"] = None
    feed_state["shrineTradeLastInvalidReason"] = None
    return True


async def _safe_ws_send(ws, payload, send_lock):
    """Send only while the transport is open; disconnect races are benign."""
    try:
        async with send_lock:
            if ws.closed:
                return False
            await ws.send_str(payload)
        return True
    except (ClientConnectionError, asyncio.TimeoutError, RuntimeError):
        return False


def select_paper_subscription_mints(rows, offset=0, limit=SHRINE_MAX_ACTIVE_SUBSCRIPTIONS):
    """Select a fair rotating batch of unique open Paper mints from the DB RPC rows."""
    mints = []
    seen = set()
    for row in rows if isinstance(rows, list) else []:
        mint = str(row.get("mint") or "").strip() if isinstance(row, dict) else str(row or "").strip()
        if MINT_RE.fullmatch(mint) and mint not in seen:
            seen.add(mint)
            mints.append(mint)
    if not mints:
        return [], 0, 0
    start = int(offset or 0) % len(mints)
    end = min(start + max(1, int(limit)), len(mints))
    selected = mints[start:end]
    next_offset = 0 if end >= len(mints) else end
    return selected, next_offset, len(mints)


async def paper_position_subscription_worker(launch_enabled, paper_mint_queue, supabase_request, feed_state):
    """Continuously rotate Shrine's free subscription slots across open Paper positions."""
    offset = 0
    while True:
        await launch_enabled.wait()
        try:
            rows = await supabase_request("POST", "rpc/sniper_open_paper_position_mints", payload={})
            selected, offset, total = select_paper_subscription_mints(
                rows, offset, SHRINE_MAX_PAPER_POSITION_SUBSCRIPTIONS
            )
            # Replace stale queued batches instead of accumulating duplicate mints.
            paper_queues = paper_mint_queue if isinstance(paper_mint_queue, (list, tuple)) else [paper_mint_queue]
            for target_queue in paper_queues:
                while True:
                    try:
                        target_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
            queued_at = int(time.time() * 1000)
            for mint in selected:
                target_queue = paper_queues[shrine_socket_shard_index(mint, len(paper_queues))]
                try:
                    target_queue.put_nowait((mint, queued_at))
                except asyncio.QueueFull:
                    feed_state["shrinePaperMintQueueDrops"] = int(feed_state.get("shrinePaperMintQueueDrops", 0)) + 1
            feed_state["shrinePaperMintTotal"] = total
            feed_state["shrinePaperMintsQueued"] = len(selected)
            feed_state["shrinePaperMintOffset"] = offset
            if selected:
                log.info(
                    "[Sniper] Shrine prioritizing open Paper positions: queued=%s total=%s next_offset=%s",
                    len(selected), total, offset,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            paused = "supabase network backoff active" in str(exc).lower() or "supabase temporarily unavailable" in str(exc).lower()
            feed_state["shrinePaperMintLastError"] = "SupabaseCircuitBreaker" if paused else type(exc).__name__
            if paused:
                log.debug("[Sniper] Shrine Paper-position subscriptions paused by shared Supabase circuit breaker")
            else:
                log.warning("[Sniper] Could not refresh Shrine Paper-position subscriptions (%s)", type(exc).__name__)
        await asyncio.sleep(PAPER_SUBSCRIPTION_REFRESH_SECONDS)


async def shrine_trade_worker(launch_enabled, mint_queue, supabase_request, feed_state, paper_mint_queue=None, *, shard_index=None, shard_count=SHRINE_SOCKET_SHARDS, position_state=None, dex_mint_queue=None, metadata_gate=None, on_trade_event=None, capture_policy=None, capture_raw_trade=None, position_mint_queue=None, on_new_token=None):
    """Consume Shrine's free Socket.IO per-token trade channel over Engine.IO WebSocket."""
    backoff = 15
    metadata_gate = metadata_gate if metadata_gate is not None else ShrineMetadataGate()
    if paper_mint_queue is None:
        paper_mint_queue = asyncio.Queue(maxsize=SHRINE_MAX_ACTIVE_SUBSCRIPTIONS * 2)
    while True:
        await launch_enabled.wait()
        active = {}
        active_last_trade_at = {}
        active_params = {}
        subscription_sequence = 0
        pending_acks = {}
        active_ack_ids = {}
        launch_metadata = {}
        launch_protocol_by_mint = {}
        launch_tasks = set()
        observation_tasks = set()
        registered_launches = {}
        last_launch_prune_at = 0.0
        expiry_tasks = set()
        metadata_tasks = set()
        retry_tasks = set()
        lane_tasks = set()
        dispatcher = None
        reconnect_delay = None
        retry_attempts = {}
        retry_pending = set()
        quote_mints = {}
        supply_by_mint = {}
        pending_trades = {}
        metadata_pending = set()
        metadata_retry_after = {}
        trade_queues = [asyncio.Queue(maxsize=SHRINE_TRADE_LANE_CAPACITY) for _ in range(SHRINE_TRADE_LANES)]
        lane_locks = [asyncio.Lock() for _ in trade_queues]
        try:
            url = "wss://sol.shrine.trade/socket.io/?EIO=4&transport=websocket"
            async with ClientSession(timeout=ClientTimeout(total=None)) as session:
                async with session.ws_connect(url, heartbeat=None, receive_timeout=90, max_msg_size=1_000_000) as ws:
                    first = await ws.receive(timeout=15)
                    if first.type != WSMsgType.TEXT or not first.data.startswith("0"):
                        raise RuntimeError("shrine_engineio_handshake_invalid")
                    send_lock = asyncio.Lock()
                    if not await _safe_ws_send(ws, "40", send_lock):
                        raise RuntimeError("shrine_websocket_handshake_send_failed")
                    connected = await ws.receive(timeout=15)
                    if connected.type != WSMsgType.TEXT or not connected.data.startswith("40"):
                        raise RuntimeError("shrine_socketio_namespace_not_connected")
                    feed_state.update({
                        "shrineTradeConnected": True,
                        "shrineTradeStatus": "connected_free",
                        "shrineTradeLastError": None,
                    })
                    log.info("[Sniper] Shrine free trade stream connected")
                    # Use the same two free sockets, not a new paid stream. Each
                    # shard consumes only its own launches to learn quote/supply
                    # before the first trade and subscribes without mint lookup.
                    max_active = SHRINE_MAX_ACTIVE_SUBSCRIPTIONS
                    if shard_index is not None:
                        launch_packet = "42" + json.dumps(["subscribe_new_tokens", {"protocols": list(SHRINE_NEW_TOKEN_PROTOCOLS)}], separators=(",", ":"))
                        if not await _safe_ws_send(ws, launch_packet, send_lock):
                            raise RuntimeError("shrine_new_token_subscribe_failed")
                        max_active -= SHRINE_LAUNCH_SUBSCRIPTION_RESERVE

                    async def persist_discovered_launch(event):
                        nonlocal last_launch_prune_at
                        if not _shrine_database_available(supabase_request):
                            registered_launches.pop(event["mint"], None)
                            return
                        try:
                            await supabase_request("POST", "rpc/sniper_launch_upsert", payload={"p_event": event})
                            now = time.monotonic()
                            if now - last_launch_prune_at >= 300.0:
                                last_launch_prune_at = now
                                try:
                                    await supabase_request("POST", "rpc/sniper_launch_prune", payload={"p_batch_size": 100})
                                except asyncio.CancelledError:
                                    raise
                                except Exception as prune_exc:
                                    log.warning("[Sniper] Launch retention prune deferred (%s)", type(prune_exc).__name__)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            registered_launches.pop(event["mint"], None)
                            feed_state["shrineLaunchPersistErrors"] = int(feed_state.get("shrineLaunchPersistErrors", 0)) + 1
                            log.warning("[Sniper] Shrine launch persist failed (%s)", type(exc).__name__)

                    async def persist_launch_source_observation(event):
                        if not _shrine_database_available(supabase_request):
                            _shrine_record_db_pause(feed_state)
                            return
                        try:
                            await supabase_request(
                                "POST", "rpc/sniper_launch_source_observation_upsert",
                                payload={"p_event": event},
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            feed_state["shrineLaunchObservationPersistErrors"] = int(
                                feed_state.get("shrineLaunchObservationPersistErrors", 0)
                            ) + 1
                            log.warning(
                                "[Sniper] Shrine launch source observation persist failed protocol=%s error=%s",
                                str(event.get("protocol") or "")[:24], type(exc).__name__,
                            )

                    def annotate_launch_protocol(event):
                        if not isinstance(event, dict):
                            return event
                        protocol = launch_protocol_by_mint.get(str(event.get("mint") or ""))
                        if protocol:
                            event["launchProtocol"] = protocol
                            # Preserve the existing generic source key; the exact
                            # protocol lives in source_details for attribution only.
                            event["launchSource"] = "shrine"
                        return event

                    sol_usd_cache = metadata_gate.sol_usd_cache
                    sol_usd_lock = metadata_gate.sol_usd_lock

                    async def current_sol_usd_price():
                        now = time.monotonic()
                        if sol_usd_cache["price"] is not None and now - sol_usd_cache["fetched_at"] < 15:
                            return sol_usd_cache["price"]
                        if now < sol_usd_cache["retry_after"]:
                            return None
                        async with sol_usd_lock:
                            now = time.monotonic()
                            if now < sol_usd_cache["retry_after"]:
                                return None
                            if sol_usd_cache["price"] is not None and now - sol_usd_cache["fetched_at"] < 15:
                                return sol_usd_cache["price"]
                            try:
                                async with session.get("https://sol.shrine.trade/sol-price", timeout=ClientTimeout(total=5)) as response:
                                    if response.status != 200:
                                        raise RuntimeError(f"shrine_sol_price_http_{response.status}")
                                    price_payload = await response.json()
                                price = float(price_payload.get("priceUSD"))
                                tick_time = float(price_payload.get("time") or 0)
                                if not math.isfinite(price) or price <= 0:
                                    raise RuntimeError("shrine_sol_price_invalid")
                                if tick_time and abs(time.time() - tick_time) > 180:
                                    raise RuntimeError("shrine_sol_price_stale")
                                sol_usd_cache.update({"price": price, "fetched_at": time.monotonic()})
                                try:
                                    await supabase_request(
                                        "POST", "rpc/sniper_sol_usd_price_upsert",
                                        payload={"p_price": price},
                                    )
                                except Exception as persist_exc:
                                    log.warning(
                                        "[Sniper] SOL/USD market-cap guard price persistence failed (%s)",
                                        type(persist_exc).__name__,
                                    )
                                feed_state["shrineSolUsdPrice"] = price
                                feed_state["shrineSolUsdPriceAt"] = int(time.time() * 1000)
                                return price
                            except Exception as exc:
                                feed_state["shrineSolUsdPriceError"] = type(exc).__name__
                                log.warning(
                                    "[Sniper] Shrine SOL/USD endpoint unavailable (%s); trying Binance fallback",
                                    type(exc).__name__,
                                )
                                # Independent public market-price fallback. This keeps
                                # stable-quote trade normalization and the young-token
                                # market-cap guard working when Shrine's endpoint fails.
                                try:
                                    async with session.get(
                                        "https://api.binance.com/api/v3/ticker/price?symbol=SOLUSDT",
                                        timeout=ClientTimeout(total=5),
                                    ) as response:
                                        if response.status != 200:
                                            raise RuntimeError(f"binance_sol_usd_http_{response.status}")
                                        fallback_payload = await response.json()
                                    fallback_price = float(fallback_payload.get("price"))
                                    if not math.isfinite(fallback_price) or fallback_price <= 0:
                                        raise RuntimeError("binance_sol_usd_invalid")
                                    sol_usd_cache.update({
                                        "price": fallback_price,
                                        "fetched_at": time.monotonic(),
                                    })
                                    feed_state["shrineSolUsdPrice"] = fallback_price
                                    feed_state["shrineSolUsdPriceAt"] = int(time.time() * 1000)
                                    feed_state["shrineSolUsdPriceSource"] = "binance_fallback"
                                    try:
                                        await supabase_request(
                                            "POST", "rpc/sniper_sol_usd_price_upsert",
                                            payload={"p_price": fallback_price},
                                        )
                                    except Exception as persist_exc:
                                        log.warning(
                                            "[Sniper] Fallback SOL/USD price persistence failed (%s)",
                                            type(persist_exc).__name__,
                                        )
                                    log.info(
                                        "[Sniper] SOL/USD fallback active source=binance price=%.6f",
                                        fallback_price,
                                    )
                                    return fallback_price
                                except Exception as fallback_exc:
                                    sol_usd_cache["retry_after"] = time.monotonic() + SHRINE_QUOTE_FAILURE_COOLDOWN
                                    feed_state["shrineSolUsdFallbackError"] = type(fallback_exc).__name__
                                    log.warning(
                                        "[Sniper] SOL/USD fallback unavailable (%s)",
                                        type(fallback_exc).__name__,
                                    )
                                    return None

                    async def refresh_sol_usd_for_live_market_cap():
                        while launch_enabled.is_set() and not ws.closed:
                            await current_sol_usd_price()
                            await asyncio.sleep(15)

                    sol_usd_refresh_task = asyncio.create_task(
                        refresh_sol_usd_for_live_market_cap()
                    )
                    metadata_tasks.add(sol_usd_refresh_task)
                    sol_usd_refresh_task.add_done_callback(metadata_tasks.discard)

                    pump_usd_cache = {"price": None, "fetched_at": 0.0}
                    pump_usd_lock = asyncio.Lock()

                    quote_usd_cache = {}
                    quote_usd_lock = asyncio.Lock()

                    async def current_quote_usd_price(quote_mint):
                        quote_mint = str(quote_mint or "").strip()
                        if not MINT_RE.fullmatch(quote_mint):
                            return None
                        now = time.monotonic()
                        cached = quote_usd_cache.get(quote_mint)
                        if cached and now - cached["fetched_at"] < (15 if cached["price"] is not None else SHRINE_QUOTE_FAILURE_COOLDOWN):
                            return cached["price"]
                        async with quote_usd_lock:
                            now = time.monotonic()
                            cached = quote_usd_cache.get(quote_mint)
                            if cached and now - cached["fetched_at"] < (15 if cached["price"] is not None else SHRINE_QUOTE_FAILURE_COOLDOWN):
                                return cached["price"]
                            try:
                                async with session.get(
                                    f"https://api.dexscreener.com/tokens/v1/solana/{quote_mint}",
                                    timeout=ClientTimeout(total=5),
                                ) as response:
                                    if response.status != 200:
                                        raise RuntimeError(f"dexscreener_quote_price_http_{response.status}")
                                    pairs = await response.json(content_type=None)
                                candidates = []
                                for pair in pairs if isinstance(pairs, list) else []:
                                    base = pair.get("baseToken") or {}
                                    if pair.get("chainId") != "solana" or str(base.get("address") or "") != quote_mint:
                                        continue
                                    price = float(pair.get("priceUsd") or 0)
                                    liquidity = float((pair.get("liquidity") or {}).get("usd") or 0)
                                    if math.isfinite(price) and price > 0 and math.isfinite(liquidity) and liquidity > 0:
                                        candidates.append((liquidity, price))
                                if not candidates:
                                    raise RuntimeError("dexscreener_quote_usd_price_missing")
                                price = max(candidates)[1]
                                quote_usd_cache[quote_mint] = {"price": price, "fetched_at": time.monotonic()}
                                if quote_mint == PUMP_MINT:
                                    feed_state["shrinePumpUsdPrice"] = price
                                    feed_state["shrinePumpUsdPriceAt"] = int(time.time() * 1000)
                                return price
                            except Exception as exc:
                                remember_shrine_value(quote_usd_cache, quote_mint, {"price": None, "fetched_at": time.monotonic()})
                                feed_state["shrineQuoteUsdPriceError"] = type(exc).__name__
                                log.warning("[Sniper] Shrine quote conversion unavailable mint=%s error=%s", quote_mint, type(exc).__name__)
                                return None

                    async def current_pump_usd_price():
                        return await current_quote_usd_price(PUMP_MINT)

                    async def persist_trade(payload, resolved_quote=None):
                        if not _shrine_database_available(supabase_request):
                            _shrine_record_db_pause(feed_state)
                            return False
                        quote_asset = str(resolved_quote or payload.get("quote") or payload.get("quoteMint") or "").strip()
                        quote_started = time.monotonic()
                        sol_usd = None
                        pump_usd = None
                        quote_usd = None
                        if payload.get("sol_amount") in (None, "") and quote_asset not in {SOL_MINT, "SOL", "WSOL"} and (quote_asset in USD_STABLE_QUOTES or quote_asset == PUMP_MINT or MINT_RE.fullmatch(quote_asset)):
                            sol_usd = await current_sol_usd_price()
                        if payload.get("sol_amount") in (None, "") and quote_asset == PUMP_MINT:
                            pump_usd = await current_pump_usd_price()
                        elif payload.get("sol_amount") in (None, "") and quote_asset not in USD_STABLE_QUOTES and quote_asset not in {SOL_MINT, "SOL", "WSOL"}:
                            quote_usd = await current_quote_usd_price(quote_asset)
                        if payload.get("sol_amount") in (None, "") and quote_asset not in {SOL_MINT, "SOL", "WSOL"}:
                            observe_shrine_timing(feed_state, "shrineTradeQuoteWait", (time.monotonic() - quote_started) * 1000)
                        # A temporary price-provider failure is retryable. Do not
                        # normalize it into a rejected event or lose the raw trade.
                        if payload.get("sol_amount") in (None, ""):
                            if quote_asset in USD_STABLE_QUOTES and not (sol_usd and sol_usd > 0):
                                return "retry"
                            if quote_asset == PUMP_MINT and not (sol_usd and sol_usd > 0 and pump_usd and pump_usd > 0):
                                return "retry"
                            if quote_asset not in USD_STABLE_QUOTES and quote_asset not in {SOL_MINT, "SOL", "WSOL"} and quote_asset != PUMP_MINT:
                                if not (sol_usd and sol_usd > 0 and quote_usd and quote_usd > 0):
                                    return "retry"
                        normalized = normalize_shrine_trade(
                            payload, quote_mint=quote_asset or None,
                            sol_usd_price=sol_usd, pump_usd_price=pump_usd,
                            quote_usd_price=quote_usd,
                            total_supply=supply_by_mint.get(str(payload.get("mint") or "")),
                        )
                        if not normalized:
                            return None
                        normalized = annotate_launch_protocol(normalized)
                        if not _shrine_database_available(supabase_request):
                            _shrine_record_db_pause(feed_state)
                            return False
                        enqueue_smart_money_trade(normalized, source="shrine")
                        # Queue the independent Live mark before the slower history write.
                        if on_trade_event is not None:
                            try:
                                await on_trade_event(normalized, "shrine")
                            except Exception:
                                feed_state["shrineTradeMarkQueueErrors"] = int(feed_state.get("shrineTradeMarkQueueErrors", 0)) + 1
                        launch_protocol = str(normalized.get("launchProtocol") or "").upper()
                        if (capture_raw_trade is not None
                                and launch_protocol not in (SHRINE_LAUNCHPAD_CREATE_PROTOCOLS - {"PUMPFUN"})
                                and not capture_raw_trade(normalized, "shrine")):
                            return True
                        try:
                            persist_started = time.monotonic()
                            await supabase_request("POST", "rpc/sniper_trade_upsert", payload={"p_event": normalized})
                            wake_exit_for_persisted_sells(position_state, [normalized])
                            observe_shrine_timing(feed_state, "shrineTradePersist", (time.monotonic() - persist_started) * 1000)
                            feed_state["tradesReceived"] = int(feed_state.get("tradesReceived", 0)) + 1
                            cap_key = "shrineTradeMarketCapPresent" if normalized.get("marketCapSol") is not None else "shrineTradeMarketCapMissing"
                            feed_state[cap_key] = int(feed_state.get(cap_key, 0)) + 1
                            feed_state["lastTradeAt"] = int(time.time() * 1000)
                            feed_state["shrineTradeLastError"] = None
                            feed_state["shrineTradeLastInvalidReason"] = None
                            return True
                        except Exception as exc:
                            if not _shrine_database_available(supabase_request):
                                _shrine_record_db_pause(feed_state)
                                return False
                            feed_state["shrineTradePersistErrors"] = int(feed_state.get("shrineTradePersistErrors", 0)) + 1
                            feed_state["shrineTradeLastError"] = type(exc).__name__
                            log.warning("[Sniper] Shrine trade persist failed (%s)", type(exc).__name__)
                            return False

                    async def persist_ready_batch(events):
                        # Live marks use their own bounded lane and must not wait
                        # behind the historical batch upsert.
                        events = [annotate_launch_protocol(event) for event in events]
                        if on_trade_event is not None:
                            for event in events:
                                try:
                                    await on_trade_event(event, "shrine")
                                except Exception:
                                    feed_state["shrineTradeMarkQueueErrors"] = int(feed_state.get("shrineTradeMarkQueueErrors", 0)) + 1
                        selected = [
                            event for event in events
                            if (capture_raw_trade is None
                                or str(event.get("launchProtocol") or "").upper()
                                   in (SHRINE_LAUNCHPAD_CREATE_PROTOCOLS - {"PUMPFUN"})
                                or capture_raw_trade(event, "shrine"))
                        ]
                        if len(selected) >= 2:
                            if not await persist_shrine_trade_batch(selected, supabase_request, feed_state):
                                return False
                        elif selected:
                            try:
                                await supabase_request("POST", "rpc/sniper_trade_upsert", payload={"p_event": selected[0]})
                                feed_state["tradesReceived"] = int(feed_state.get("tradesReceived", 0)) + 1
                                feed_state["lastTradeAt"] = int(time.time() * 1000)
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                return False
                        wake_exit_for_persisted_sells(position_state, selected)
                        for event in events:
                            enqueue_smart_money_trade(event, source="shrine")
                        return True

                    async def replay_pending(queued, mint, quote):
                        nonlocal batch_retry_after
                        retry_queue = []
                        offset = 0
                        while offset < len(queued):
                            if not _shrine_database_available(supabase_request):
                                # Existing bounded pending-quote buffer is retained;
                                # no calls to DB or quote APIs during the pause.
                                retry_queue.extend(queued[offset:])
                                break
                            if time.monotonic() >= batch_retry_after:
                                events = ready_shrine_trade_prefix(
                                    queued[offset:], {mint: quote}, supply_by_mint, {})
                                if len(events) >= 2:
                                    if await persist_ready_batch(events):
                                        offset += len(events)
                                        continue
                                    if not _shrine_database_available(supabase_request):
                                        retry_queue.extend(queued[offset:])
                                        break
                                    batch_retry_after = time.monotonic() + 60.0
                            result = await persist_trade(queued[offset], quote)
                            if result == "retry":
                                # No more price-provider requests for this backlog
                                # during the same failed conversion. Keep raw order.
                                retry_queue.extend(queued[offset:])
                                break
                            if result is not True:
                                retry_queue.append(queued[offset])
                            offset += 1
                        return retry_queue

                    async def handle_trade(payload):
                        if not _shrine_database_available(supabase_request):
                            _shrine_record_db_pause(feed_state)
                            return
                        mint_value = str(payload.get("mint") or "").strip() if isinstance(payload, dict) else ""
                        async with lane_locks[shrine_trade_lane_index(mint_value)]:
                            metadata_quote = quote_mints.get(mint_value) if isinstance(payload, dict) else None
                            event_quote = (payload.get("quote") or payload.get("quoteMint")) if isinstance(payload, dict) else None
                            # Trust only protocol-known quote assets from the trade packet.
                            # Arbitrary SPL quote mints still require Shrine metadata so a
                            # stale/incorrect event field can never silently skew SOL value.
                            trusted_event_quote = trusted_shrine_event_quote(event_quote)
                            quote_value = metadata_quote or trusted_event_quote or metadata_gate.launch_quote(mint_value)
                            # Resolve metadata only for genuinely unknown quote assets.
                            # Common protocol quotes are taken directly from the trade packet.
                            if (isinstance(payload, dict) and MINT_RE.fullmatch(mint_value)
                                    and shrine_metadata_needed(payload, quote_value, supply_by_mint.get(mint_value))
                                    and mint_value not in metadata_pending
                                    and shrine_metadata_retry_allowed(mint_value, time.monotonic(), metadata_retry_after)
                                    and metadata_gate.available(time.monotonic())):
                                metadata_pending.add(mint_value)
                                task = asyncio.create_task(resolve_quote_mint(mint_value))
                                metadata_tasks.add(task)
                                task.add_done_callback(metadata_tasks.discard)
                            # Retry earlier raw events for this mint whenever a fresh
                            # event arrives. This recovers transient DexScreener/SOL
                            # quote-price outages without dropping the original trades.
                            if quote_value and pending_trades.get(mint_value):
                                queued = pending_trades.pop(mint_value, [])
                                retry_queue = await replay_pending(queued, mint_value, quote_value)
                                if retry_queue:
                                    pending_trades[mint_value] = retry_queue[-20:]
                            if (
                                isinstance(payload, dict)
                                and payload.get("sol_amount") in (None, "")
                                and not quote_value
                            ):
                                pending = pending_trades.setdefault(mint_value, [])
                                if len(pending) < 20:
                                    pending.append(payload)
                                return
                            persist_result = await persist_trade(payload, quote_value)
                            if persist_result == "retry":
                                pending = pending_trades.setdefault(mint_value, [])
                                if len(pending) < 20:
                                    pending.append(payload)
                                    feed_state["shrineTradePendingQuoteRetries"] = int(feed_state.get("shrineTradePendingQuoteRetries", 0)) + 1
                                else:
                                    feed_state["shrineTradePendingQuoteDrops"] = int(feed_state.get("shrineTradePendingQuoteDrops", 0)) + 1
                                return
                            if persist_result is None:
                                feed_state["shrineTradeInvalidEvents"] = int(feed_state.get("shrineTradeInvalidEvents", 0)) + 1
                                context = {"payload_type": type(payload).__name__}
                                if not isinstance(payload, dict):
                                    reason = "payload_not_object"
                                elif not payload.get("mint"):
                                    reason = "missing_mint"
                                elif not payload.get("signature"):
                                    reason = "missing_signature"
                                else:
                                    diagnostic_quote = str(quote_value or "")[:64]
                                    sol_raw = payload.get("sol_amount")
                                    quote_raw = payload.get("quote_amount")
                                    if not isinstance(payload.get("is_buy"), bool):
                                        reason = "invalid_is_buy"
                                    elif sol_raw in (None, "") and diagnostic_quote not in {SOL_MINT, "SOL", "WSOL"}:
                                        reason = "no_sol_value_for_quote"
                                    elif not payload.get("token_amount") or not payload.get("price") or not payload.get("timestamp"):
                                        reason = "missing_amount_price_or_timestamp"
                                    else:
                                        reason = "invalid_numeric_value"
                                    context = {
                                        "quote": diagnostic_quote or None,
                                        "has_sol_amount": sol_raw not in (None, ""),
                                        "has_quote_amount": quote_raw not in (None, ""),
                                        "has_token_amount": payload.get("token_amount") not in (None, ""),
                                        "has_price": payload.get("price") not in (None, ""),
                                        "has_timestamp": payload.get("timestamp") not in (None, ""),
                                        "has_signature": bool(payload.get("signature")),
                                    }
                                feed_state["shrineTradeLastInvalidReason"] = reason
                                feed_state["shrineTradeLastInvalidContext"] = context if isinstance(payload, dict) else {"payload_type": type(payload).__name__}
                                log.info("[Sniper] Shrine trade event rejected reason=%s context=%s", reason, feed_state["shrineTradeLastInvalidContext"])
                                return
                            if persist_result is False:
                                return

                    batch_retry_after = 0.0

                    async def handle_trade_batch(payloads):
                        nonlocal batch_retry_after
                        # A single unknown quote must not disable batching for
                        # every other ready event in the FIFO lane. Persist
                        # contiguous ready runs, then process slow events via
                        # the existing path; never overtake an earlier event.
                        offset = 0
                        while offset < len(payloads):
                            if not _shrine_database_available(supabase_request):
                                _shrine_record_db_pause(feed_state, len(payloads) - offset)
                                return
                            if time.monotonic() >= batch_retry_after:
                                payload = payloads[offset]
                                mint = str(payload.get("mint") or "").strip() if isinstance(payload, dict) else ""
                                async with lane_locks[shrine_trade_lane_index(mint)]:
                                    events = ready_shrine_trade_prefix(
                                        payloads[offset:], quote_mints, supply_by_mint, pending_trades, metadata_gate.launch_quote,
                                    )
                                    if len(events) >= 2:
                                        if await persist_ready_batch(events):
                                            offset += len(events)
                                            continue
                                        # Idempotent fallback; throttle only genuine RPC failure,
                                        # not a packet requiring quote metadata.
                                        if not _shrine_database_available(supabase_request):
                                            _shrine_record_db_pause(feed_state, len(payloads) - offset)
                                            return
                                        batch_retry_after = time.monotonic() + 60.0
                            try:
                                await handle_trade(payloads[offset])
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                feed_state["shrineTradeLaneErrors"] = int(feed_state.get("shrineTradeLaneErrors", 0)) + 1
                                log.warning("[Sniper] Shrine FIFO fallback event failed (%s)", type(exc).__name__)
                            offset += 1

                    async def resolve_quote_mint(mint):
                        retry_delay = None
                        try:
                            if not _shrine_database_available(supabase_request) or not metadata_gate.try_acquire(time.monotonic()):
                                return
                            try:
                                async with session.get(
                                    "https://sol.shrine.trade/metadata", params={"mint": mint},
                                    timeout=ClientTimeout(total=10),
                                ) as response:
                                    if response.status == 429:
                                        retry_delay = metadata_gate.rate_limited(time.monotonic(), response.headers.get("Retry-After"))
                                        feed_state["shrineTradeMetadataRateLimited"] = int(feed_state.get("shrineTradeMetadataRateLimited", 0)) + 1
                                        log.warning("[Sniper] Shrine shared metadata cooldown %.0fs (HTTP 429); live streams remain active", retry_delay)
                                        raise RuntimeError("shrine_metadata_http_429")
                                    if response.status != 200:
                                        raise RuntimeError(f"shrine_metadata_http_{response.status}")
                                    metadata = await response.json()
                            finally:
                                metadata_gate.release()
                            if not isinstance(metadata, dict):
                                raise RuntimeError("shrine_metadata_empty_response")
                            quote = str(metadata.get("quote") or (metadata.get("pumpfun") or {}).get("quote_mint") or "").strip()
                            if not quote:
                                raise RuntimeError("shrine_metadata_quote_missing")
                            async with lane_locks[shrine_trade_lane_index(mint)]:
                                remember_shrine_value(quote_mints, mint, quote)
                                metadata_retry_after.pop(mint, None)
                                # Only use a supply fallback from a verified mint
                                # response; provider marketcap remains preferred.
                                verified_supply = _positive_finite(metadata.get("total_supply"))
                                if (str(metadata.get("mint") or "") == mint and verified_supply
                                        and str(metadata.get("program") or "").upper() == "PUMPFUN"
                                        and "mint_authority" in metadata and metadata.get("mint_authority") is None):
                                    remember_shrine_value(supply_by_mint, mint, verified_supply)
                                queued = pending_trades.get(mint, [])
                                retry_queue = await replay_pending(queued, mint, quote)
                                if retry_queue:
                                    pending_trades[mint] = retry_queue[-20:]
                                    feed_state["shrineTradePendingQuoteRetries"] = int(feed_state.get("shrineTradePendingQuoteRetries", 0)) + len(retry_queue)
                                else:
                                    pending_trades.pop(mint, None)
                                log.info("[Sniper] Shrine quote resolved mint=%s quote=%s pending=%s retry=%s", mint, quote, len(queued), len(retry_queue))
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            error_detail = str(exc).strip()[:100] or type(exc).__name__
                            remember_shrine_value(metadata_retry_after, mint, time.monotonic() + shrine_metadata_cooldown_seconds(error_detail, retry_delay))
                            feed_state["shrineTradeQuoteLookupFailures"] = int(feed_state.get("shrineTradeQuoteLookupFailures", 0)) + 1
                            feed_state["shrineTradeLastQuoteLookupError"] = error_detail
                            feed_state["shrineTradeLastError"] = type(exc).__name__
                            feed_state["shrineTradeLastInvalidReason"] = "metadata_quote_lookup_failed"
                            if "429" not in error_detail:
                                log.warning("[Sniper] Shrine quote lookup failed mint=%s error=%s pending_preserved=%s", mint, error_detail, len(pending_trades.get(mint, [])))
                        finally:
                            metadata_pending.discard(mint)

                    async def retry_failed_subscription(target, attempt):
                        try:
                            # A just-created mint can briefly be unknown to Shrine's
                            # index. Retry with bounded backoff instead of losing its
                            # first-minute trade window after one early 404/limit ack.
                            await asyncio.sleep(min(2 ** max(0, attempt - 1), 8))
                            if not launch_enabled.is_set() or ws.closed or target in active:
                                return
                            queued_at = int(time.time() * 1000)
                            if not enqueue_fresh_launch_mint(mint_queue, target, queued_at, feed_state):
                                log.warning("[Sniper] Shrine retry queue rejected mint=%s attempt=%s", target, attempt)
                                return
                            log.info("[Sniper] Shrine retry queued mint=%s attempt=%s", target, attempt)
                        finally:
                            retry_pending.discard(target)

                    def release_subscription(mint):
                        active.pop(mint, None)
                        active_last_trade_at.pop(mint, None)
                        active_params.pop(mint, None)
                        ack_id = active_ack_ids.pop(mint, None)
                        if ack_id is not None:
                            pending_acks.pop(ack_id, None)
                        feed_state["shrineTradeSubscriptions"] = len(active)

                    def fail_subscription(mint, context):
                        feed_state["shrineTradeLastError"] = "subscription_error"
                        feed_state["shrineTradeSubscriptionErrors"] = int(feed_state.get("shrineTradeSubscriptionErrors", 0)) + 1
                        feed_state["shrineTradeLastSubscriptionError"] = context
                        if not mint or mint not in active or mint in retry_pending:
                            return
                        release_subscription(mint)
                        # Pool index may not be available yet. Retry by mint
                        # after the first pool failure instead of sticking to
                        # a failed pool lookup.
                        launch_metadata.pop(mint, None)
                        attempt = int(retry_attempts.get(mint, 0)) + 1
                        if attempt <= 3:
                            retry_attempts[mint] = attempt
                            retry_pending.add(mint)
                            task = asyncio.create_task(retry_failed_subscription(mint, attempt))
                            retry_tasks.add(task)
                            task.add_done_callback(retry_tasks.discard)

                    async def subscribe_dispatcher():
                        nonlocal subscription_sequence
                        while launch_enabled.is_set() and not ws.closed:
                            # Protected live positions keep first priority. After that,
                            # fresh CREATE launches must win over the DEX/Paper queues so
                            # their first-minute trade tape is not starved by older signals.
                            next_subscription = None
                            if position_mint_queue is not None:
                                try:
                                    next_subscription = (position_mint_queue, position_mint_queue.get_nowait())
                                    position_mint_queue.task_done()
                                except asyncio.QueueEmpty:
                                    pass
                            if next_subscription is None:
                                next_subscription = take_shrine_subscription(mint_queue, paper_mint_queue, dex_mint_queue)
                            if next_subscription is None:
                                # A new launch waits at most one short idle poll, not
                                # a two-second wait on an unrelated empty Paper queue.
                                await asyncio.sleep(0.05)
                                continue
                            queue_used, (mint, queued_at) = next_subscription
                            now_ms = int(time.time() * 1000)
                            if now_ms - queued_at >= 60_000:
                                feed_state["shrineTradeQueueExpired"] = int(feed_state.get("shrineTradeQueueExpired", 0)) + 1
                                continue
                            if not MINT_RE.fullmatch(str(mint or "")):
                                feed_state["shrineTradeLastInvalidReason"] = "invalid_queued_mint"
                                continue
                            if mint in active:
                                continue
                            if capture_policy is not None and not capture_policy.needs_subscription(mint):
                                continue
                            if len(active) >= max_active and queue_used is position_mint_queue:
                                # Positions may preempt any completed/expired candidate, never other positions.
                                protected = set((position_state or {}).get("_shrineProtectedMints", ()))
                                victim = next((key for key in active if key not in protected), None)
                                if victim:
                                    params = active_params.get(victim, {"mint": victim})
                                    if not await _safe_ws_send(ws, "42" + json.dumps(["unsubscribe_trades", params], separators=(",", ":")), send_lock):
                                        await ws.close()
                                        return
                                    release_subscription(victim)
                            if len(active) >= max_active and queue_used is mint_queue:
                                # Do not evict a live position or an actively
                                # trading/young mint. The position snapshot is
                                # maintained by the existing mark worker.
                                snapshot_at = (position_state or {}).get("_shrineProtectedMintsAt")
                                if isinstance(snapshot_at, (int, float)) and time.monotonic() - snapshot_at <= 60:
                                    victim = select_shrine_quiet_preemption(
                                        active, active_last_trade_at, time.monotonic(),
                                        (position_state or {}).get("_shrineProtectedMints", ()),
                                    )
                                    if victim:
                                        params = active_params.get(victim, {"mint": victim})
                                        if not await _safe_ws_send(ws, "42" + json.dumps(["unsubscribe_trades", params], separators=(",", ":")), send_lock):
                                            await ws.close()
                                            return
                                        release_subscription(victim)
                                        feed_state["shrineTradeQuietPreemptions"] = int(feed_state.get("shrineTradeQuietPreemptions", 0)) + 1
                            if len(active) >= max_active:
                                feed_state["shrineTradeQueueDeferred"] = int(feed_state.get("shrineTradeQueueDeferred", 0)) + 1
                                try:
                                    queue_used.put_nowait((mint, queued_at))
                                except asyncio.QueueFull:
                                    feed_state["shrineTradeQueueDrops"] = int(feed_state.get("shrineTradeQueueDrops", 0)) + 1
                                await asyncio.sleep(0.5)
                                continue
                            discovered = launch_metadata.get(mint)
                            params = {"pool": discovered["pool"]} if discovered else {"mint": mint}
                            subscription_sequence += 1
                            ack_id = subscription_sequence
                            subscribed_at = time.monotonic()
                            active[mint] = subscribed_at
                            active_last_trade_at[mint] = subscribed_at
                            active_params[mint] = params
                            pending_acks[ack_id] = (mint, subscribed_at)
                            active_ack_ids[mint] = ack_id
                            packet = "42" + str(ack_id) + json.dumps(["subscribe_trades", params], separators=(",", ":"))
                            if not await _safe_ws_send(ws, packet, send_lock):
                                feed_state["shrineTradeLastError"] = "subscription_send_disconnected"
                                log.info("[Sniper] Shrine subscription send lost its WebSocket; reconnecting")
                                try:
                                    await ws.close()
                                except Exception:
                                    pass
                                return
                            if active.get(mint) != subscribed_at:
                                continue
                            feed_state["shrineTradeSubscriptions"] = len(active)
                            feed_state["shrineTradeSubscriptionsSent"] = int(feed_state.get("shrineTradeSubscriptionsSent", 0)) + 1
                            feed_state["shrineTradeLastSubscriptionAt"] = int(time.time() * 1000)
                            feed_state["shrineTradeLastSubscriptionMint"] = mint
                            log.info("[Sniper] Shrine trade subscription sent mint=%s active=%s", mint, len(active))
                            async def expire(target, started_at):
                                try:
                                    while active.get(target) == started_at and not ws.closed:
                                        await asyncio.sleep(5)
                                        if active.get(target) != started_at or ws.closed:
                                            return
                                        last_trade_at = active_last_trade_at.get(target, active.get(target, time.monotonic()))
                                        quiet_limit = (
                                            SHRINE_SUBSCRIPTION_TTL_SECONDS
                                            if last_trade_at > active.get(target, last_trade_at)
                                            else SHRINE_QUIET_SUBSCRIPTION_TTL_SECONDS
                                        )
                                        if capture_policy is not None and capture_policy.enabled:
                                            if target in (position_state or {}).get("_shrineProtectedMints", ()):
                                                continue
                                            if capture_policy.needs_subscription(target) and time.monotonic() - last_trade_at < quiet_limit:
                                                continue
                                        elif time.monotonic() - last_trade_at < quiet_limit:
                                            continue
                                        params = active_params.get(target, {"mint": target})
                                        release_subscription(target)
                                        await _safe_ws_send(
                                            ws,
                                            "42" + json.dumps(["unsubscribe_trades", params], separators=(",", ":")),
                                            send_lock,
                                        )
                                        log.info("[Sniper] Shrine quiet subscription rotated mint=%s", target)
                                        return
                                except asyncio.CancelledError:
                                    raise
                                except Exception as exc:
                                    log.debug("[Sniper] Shrine subscription expiry ended (%s)", type(exc).__name__)
                            task = asyncio.create_task(expire(mint, subscribed_at))
                            expiry_tasks.add(task)
                            task.add_done_callback(expiry_tasks.discard)

                    for queue in trade_queues:
                        task = asyncio.create_task(shrine_trade_lane(
                            queue, handle_trade, feed_state, trade_queues, batch_handler=handle_trade_batch,
                        ))
                        lane_tasks.add(task)
                    dispatcher = asyncio.create_task(subscribe_dispatcher())
                    backoff = 15
                    last_fresh_trade_mono = time.monotonic()
                    subscriptions_at_fresh = int(feed_state.get("shrineTradeSubscriptionsSent", 0) or 0)
                    stale_market_reconnect = False

                    async def stale_market_watchdog():
                        nonlocal stale_market_reconnect
                        while launch_enabled.is_set() and not ws.closed:
                            await asyncio.sleep(5)
                            if not launch_enabled.is_set() or ws.closed:
                                return
                            sent = int(feed_state.get("shrineTradeSubscriptionsSent", 0) or 0)
                            if shrine_market_stream_stale(
                                time.monotonic(), last_fresh_trade_mono, len(active),
                                max(0, sent - subscriptions_at_fresh),
                            ):
                                stale_market_reconnect = True
                                feed_state["shrineTradeStaleReconnects"] = int(
                                    feed_state.get("shrineTradeStaleReconnects", 0) or 0
                                ) + 1
                                log.warning("[Sniper] Shrine market stream stale despite active subscriptions; reconnecting its socket")
                                await ws.close()
                                return

                    lane_tasks.add(asyncio.create_task(stale_market_watchdog()))
                    while launch_enabled.is_set() and not ws.closed:
                        message = await ws.receive(timeout=90)
                        if message.type == WSMsgType.TEXT:
                            raw = message.data
                            if raw == "2":
                                if not await _safe_ws_send(ws, "3", send_lock):
                                    raise RuntimeError("shrine_websocket_pong_failed")
                                continue
                            if raw.startswith("2"):
                                if not await _safe_ws_send(ws, "3" + raw[1:], send_lock):
                                    raise RuntimeError("shrine_websocket_pong_failed")
                                continue
                            if raw.startswith("43"):
                                ack = parse_shrine_subscription_ack(raw)
                                if ack:
                                    ack_id, reply = ack
                                    target = pending_acks.pop(ack_id, None)
                                    if target:
                                        mint, subscribed_at = target
                                        if active.get(mint) == subscribed_at:
                                            active_ack_ids.pop(mint, None)
                                            if reply.get("ok") is True:
                                                launch_metadata.pop(mint, None)
                                            else:
                                                context = shrine_subscription_error_context(reply)
                                                context["mint"] = mint
                                                fail_subscription(mint, context)
                                continue
                            if not raw.startswith("42"):
                                continue
                            try:
                                packet = json.loads(raw[2:])
                            except (TypeError, ValueError):
                                continue
                            if not isinstance(packet, list) or len(packet) < 2:
                                continue
                            event_name, payload = packet[0], packet[1]
                            if event_name in {"subscription_error", "error"}:
                                context = shrine_subscription_error_context(payload)
                                fail_subscription(context.get("mint"), context)
                                log.warning("[Sniper] Shrine subscription error context=%s", context)
                                continue
                            if event_name == "new_token" and shard_index is not None:
                                discovered = normalize_shrine_new_token(payload)
                                if not discovered:
                                    continue
                                mint = discovered["mint"]
                                protocol = discovered["protocol"]
                                launch = discovered.get("launch")
                                launch_capture_allowed = True
                                if launch and capture_policy is not None:
                                    launch_capture_allowed = capture_policy.register_launch(launch)
                                if shrine_socket_shard_index(mint, shard_count) != int(shard_index):
                                    continue
                                remember_shrine_value(launch_metadata, mint, discovered)
                                if launch:
                                    remember_shrine_value(launch_protocol_by_mint, mint, protocol)
                                    remember_shrine_value(quote_mints, mint, discovered["quote"])
                                    remember_shrine_value(supply_by_mint, mint, discovered["supply"])
                                # Persist every provider observation, including AMM
                                # pool creations, without promoting pools to launches.
                                if len(observation_tasks) < 16:
                                    task = asyncio.create_task(
                                        persist_launch_source_observation(discovered["observation"])
                                    )
                                    observation_tasks.add(task)
                                    task.add_done_callback(observation_tasks.discard)
                                    feed_state["shrineNewTokenObservations"] = int(
                                        feed_state.get("shrineNewTokenObservations", 0)
                                    ) + 1
                                else:
                                    feed_state["shrineLaunchObservationDrops"] = int(
                                        feed_state.get("shrineLaunchObservationDrops", 0)
                                    ) + 1
                                if launch:
                                    if protocol in SHRINE_LAUNCHPAD_CREATE_PROTOCOLS:
                                        feed_state["shrineLaunchpadCreates"] = int(
                                            feed_state.get("shrineLaunchpadCreates", 0)
                                        ) + 1
                                    if launch_capture_allowed and mint not in active and mint not in registered_launches:
                                        enqueue_fresh_launch_mint(mint_queue, mint, int(time.time() * 1000), feed_state)
                                    # Pre-Launch CREATE intake is independent from First Launch's
                                    # first-buy claim. A first trade can arrive before this metadata
                                    # event; that must not suppress the CREATE proof/Pre-Launch lane.
                                    if (protocol in {"BONK", "STONKFUN", "METEORA_DBC"}
                                            and callable(on_new_token)):
                                        try:
                                            on_new_token({
                                                **launch, "signature": None, "eventType": "create",
                                                "quoteMint": discovered["quote"],
                                                "launchpad": launch.get("launchpad") or protocol,
                                            })
                                        except Exception as callback_exc:
                                            feed_state["shrineCreateSignatureLookupQueueErrors"] = int(
                                                feed_state.get("shrineCreateSignatureLookupQueueErrors", 0)
                                            ) + 1
                                            log.warning("[Sniper] Shrine CREATE signature lookup enqueue failed (%s)",
                                                        type(callback_exc).__name__)
                                    # Keep the existing live First Launch candidate path
                                    # strictly Pump.fun-only. Other launchpads are observed
                                    # and their trades recorded for attribution; no BUY route
                                    # or entry/exit mechanic is changed here.
                                    if (protocol == "PUMPFUN" and launch_capture_allowed
                                            and mint not in registered_launches and len(launch_tasks) < 16):
                                        remember_shrine_value(registered_launches, mint, True)
                                        task = asyncio.create_task(persist_discovered_launch(launch))
                                        launch_tasks.add(task)
                                        task.add_done_callback(launch_tasks.discard)
                                        feed_state["shrineNewTokensDiscovered"] = int(
                                            feed_state.get("shrineNewTokensDiscovered", 0)
                                        ) + 1
                                else:
                                    feed_state["shrinePoolCreates"] = int(
                                        feed_state.get("shrinePoolCreates", 0)
                                    ) + 1
                                continue
                            if event_name != "trade":
                                continue
                            feed_state["shrineTradeEventsSeen"] = int(feed_state.get("shrineTradeEventsSeen", 0)) + 1
                            feed_state["shrineTradeLastEventAt"] = int(time.time() * 1000)
                            feed_state["shrineTradeLastEventMint"] = str(payload.get("mint") or "")[:64] if isinstance(payload, dict) else None
                            mint_value = str(payload.get("mint") or "").strip() if isinstance(payload, dict) else ""
                            if mint_value:
                                annotate_launch_protocol(payload)
                                retry_attempts.pop(mint_value, None)
                                if mint_value in active:
                                    active_last_trade_at[mint_value] = time.monotonic()
                                    # A real trade also proves the subscription
                                    # succeeded if the ack was lost.
                                    ack_id = active_ack_ids.pop(mint_value, None)
                                    if ack_id is not None:
                                        pending_acks.pop(ack_id, None)
                                        launch_metadata.pop(mint_value, None)
                            received_mono = time.monotonic()
                            lag_ms = None
                            if isinstance(payload, dict):
                                try:
                                    timestamp = float(payload.get("timestamp"))
                                    if math.isfinite(timestamp) and timestamp > 0:
                                        event_ms = timestamp * 1000 if timestamp < 1_000_000_000_000 else timestamp
                                        lag_ms = time.time() * 1000 - event_ms
                                        observe_shrine_timing(feed_state, "shrineTradeIngressLag", lag_ms)
                                        # Heartbeats, old backfill and future timestamps are
                                        # not evidence that the current market feed is alive.
                                        if -2000 <= lag_ms <= 5000:
                                            last_fresh_trade_mono = received_mono
                                            subscriptions_at_fresh = int(feed_state.get("shrineTradeSubscriptionsSent", 0) or 0)
                                except (TypeError, ValueError, OverflowError):
                                    pass
                            freshness_key = shrine_ingress_freshness_key(lag_ms)
                            feed_state[freshness_key] = int(feed_state.get(freshness_key, 0)) + 1
                            if capture_policy is not None and not capture_policy.needs_subscription(mint_value):
                                feed_state["shrineTradeFiltered"] = int(feed_state.get("shrineTradeFiltered", 0)) + 1
                                continue
                            if not _shrine_database_available(supabase_request):
                                _shrine_record_db_pause(feed_state)
                                continue
                            queue = trade_queues[shrine_trade_lane_index(mint_value)]
                            was_full = queue.full()
                            if was_full:
                                feed_state["shrineTradeLaneBackpressure"] = int(feed_state.get("shrineTradeLaneBackpressure", 0)) + 1
                            # Backpressure rather than dropping possible first-buy evidence.
                            await queue.put((payload, received_mono))
                            if was_full:
                                observe_shrine_timing(feed_state, "shrineTradeBackpressure", (time.monotonic() - received_mono) * 1000)
                            feed_state["shrineTradeLaneDepth"] = sum(q.qsize() for q in trade_queues)

                        elif message.type in (WSMsgType.CLOSED, WSMsgType.CLOSE, WSMsgType.ERROR):
                            raise RuntimeError("shrine_websocket_closed")
                    if stale_market_reconnect:
                        raise RuntimeError("shrine_market_stream_stale")
                    dispatcher.cancel()
                    try:
                        await dispatcher
                    except asyncio.CancelledError:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            feed_state["shrineTradeConnected"] = False
            feed_state["shrineTradeStatus"] = "reconnecting" if launch_enabled.is_set() else "stopped"
            feed_state["shrineTradeLastError"] = type(exc).__name__
            if launch_enabled.is_set():
                log.warning("[Sniper] Shrine free trade stream disconnected (%s); retry in %ss", type(exc).__name__, backoff)
                reconnect_delay = backoff
                backoff = min(backoff * 2, 180)
        finally:
            tasks = tuple(expiry_tasks) + tuple(metadata_tasks) + tuple(retry_tasks) + tuple(lane_tasks) + tuple(launch_tasks) + tuple(observation_tasks)
            if dispatcher is not None:
                tasks += (dispatcher,)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            remaining = sum(q.qsize() for q in trade_queues)
            if remaining:
                feed_state["shrineTradeLaneDisconnectPending"] = int(feed_state.get("shrineTradeLaneDisconnectPending", 0)) + remaining
            feed_state["shrineTradeLaneDepth"] = 0
            feed_state["shrineTradeConnected"] = False
            feed_state["shrineTradeSubscriptions"] = 0
            if not launch_enabled.is_set():
                feed_state["shrineTradeStatus"] = "stopped"
        if reconnect_delay is not None:
            await asyncio.sleep(reconnect_delay)
