from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import quote

from aiohttp import ClientSession, ClientTimeout

from shrine_trade_feed import enqueue_fresh_launch_mint, shrine_socket_shard_index
from smart_money_shadow_policy import evaluate_shadow_exit

log = logging.getLogger("zombcash.sniper.discovery")
DEX_API = "https://api.dexscreener.com"
GECKO_API = "https://api.geckoterminal.com/api/v2"
POLL_SECONDS = 120
MAX_MINTS = 180
MINT_RE = re.compile(r"(?<![1-9A-HJ-NP-Za-km-z])[1-9A-HJ-NP-Za-km-z]{32,44}(?![1-9A-HJ-NP-Za-km-z])")
WRAPPED_SOL = "So11111111111111111111111111111111111111112"

_DISCOVERY_SUBSCRIPTION_UNTIL: dict[str, float] = {}
DISCOVERY_SUBSCRIPTION_TTL_SECONDS = 600
DISCOVERY_SUBSCRIPTION_BATCH = 30
DEX_SOURCE_BACKOFF_UNTIL = 0.0
DEX_SOURCE_BACKOFF_SECONDS = 180

DEFAULT_TELEGRAM_CHANNELS = (
    "solanatokensnew",
    "pumpfunnewpools",
    "solanadexscreeneralerts",
    "solana_whales_tracker",
)
DEFAULT_X_ACCOUNTS = (
    "blknoiz06", "theunipcs", "SOLWHALEDYOR",
    "Pumpfun", "dexscreener", "birdeye_so",
)


def _num(value, default=0.0):
    try:
        result = float(value)
        return result if result == result and abs(result) != float("inf") else default
    except (TypeError, ValueError):
        return default


def _csv_env(name, fallback):
    raw = os.getenv(name, "").strip()
    if not raw:
        return list(fallback)
    return [x.strip().lstrip("@") for x in raw.split(",") if x.strip()]


def _remember(bucket, mint, source, detail=None):
    if not MINT_RE.fullmatch(str(mint or "")):
        return
    row = bucket.setdefault(mint, {"sources": set(), "details": {}})
    row["sources"].add(source)
    if detail:
        row["details"][source] = detail


async def _json(session, url, *, headers=None, params=None):
    async with session.get(url, headers=headers, params=params) as response:
        if response.status == 429:
            raise RuntimeError("provider_rate_limited")
        response.raise_for_status()
        return await response.json(content_type=None)


async def _load_dex_sources(session, bucket, stats):
    global DEX_SOURCE_BACKOFF_UNTIL
    endpoints = (
        ("dex_latest_boost", f"{DEX_API}/token-boosts/latest/v1"),
        ("dex_top_boost", f"{DEX_API}/token-boosts/top/v1"),
        ("dex_latest_ads", f"{DEX_API}/ads/latest/v1"),
    )
    if time.monotonic() < DEX_SOURCE_BACKOFF_UNTIL:
        for source, _url in endpoints:
            stats[source] = "backoff"
        return
    for source, url in endpoints:
        try:
            raw = await _json(session, url)
            rows = raw if isinstance(raw, list) else []
            for item in rows:
                if str(item.get("chainId") or "").lower() != "solana":
                    continue
                mint = str(item.get("tokenAddress") or "").strip()
                _remember(bucket, mint, source, {
                    "url": str(item.get("url") or "")[:300],
                    "amount": _num(item.get("amount") or item.get("totalAmount")),
                    "description": str(item.get("description") or "")[:240],
                })
            stats[source] = len(rows)
        except Exception as exc:
            stats[source] = 0
            message = str(exc).lower()
            if "rate_limited" in message or "429" in message:
                DEX_SOURCE_BACKOFF_UNTIL = time.monotonic() + DEX_SOURCE_BACKOFF_SECONDS
                log.warning("[Discovery] DexScreener rate limit; all DexScreener source calls paused for %ss",
                            DEX_SOURCE_BACKOFF_SECONDS)
                break
            log.info("[Discovery] %s unavailable (%s)", source, type(exc).__name__)


async def _load_gecko_new_pools(session, bucket, stats):
    source = "geckoterminal_new_pools"
    try:
        raw = await _json(session, f"{GECKO_API}/networks/solana/new_pools",
                          headers={"accept": "application/json"})
        rows = (raw.get("data") or []) if isinstance(raw, dict) else []
        for item in rows:
            attrs = item.get("attributes") or {}
            relationships = item.get("relationships") or {}
            base = ((relationships.get("base_token") or {}).get("data") or {}).get("id") or ""
            mint = str(base).removeprefix("solana_")
            _remember(bucket, mint, source, {
                "pool": str(attrs.get("address") or "")[:128],
                "name": str(attrs.get("name") or "")[:120],
                "reserve_usd": _num(attrs.get("reserve_in_usd")),
            })
        stats[source] = len(rows)
    except Exception as exc:
        stats[source] = 0
        log.info("[Discovery] GeckoTerminal unavailable (%s)", type(exc).__name__)


async def _load_telegram_rss(session, bucket, stats):
    channels = _csv_env("SNIPER_DISCOVERY_TELEGRAM_CHANNELS", DEFAULT_TELEGRAM_CHANNELS)
    total = 0
    for channel in channels:
        source = "telegram:" + channel
        try:
            async with session.get(
                f"https://t.me/s/{quote(channel)}",
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130 Safari/537.36",
                         "Accept": "text/html,application/xhtml+xml,*/*"},
            ) as response:
                response.raise_for_status()
                body = await response.text()
            hits = set(MINT_RE.findall(body))
            for mint in hits:
                pos = body.find(mint)
                excerpt = re.sub(r"<[^>]+>", " ", body[max(0, pos - 500):pos + 500])
                excerpt = re.sub(r"\s+", " ", excerpt)[:400]
                _remember(bucket, mint, source, {
                    "link": f"https://t.me/s/{channel}",
                    "excerpt": excerpt,
                })
                total += 1
            log.info("[Discovery] Telegram public channel=%s mint_hits=%s", channel, len(hits))
        except Exception as exc:
            log.info("[Discovery] Telegram public channel=%s unavailable (%s)",
                     channel, type(exc).__name__)
    stats["telegram_public"] = total
def _best_sol_pair(rows, mint):
    """Return only SOL-quoted pairs so priceNative is always denominated in SOL."""
    matches = []
    for pair in rows if isinstance(rows, list) else []:
        if str(pair.get("chainId") or "").lower() != "solana":
            continue
        base = pair.get("baseToken") or {}
        quote = pair.get("quoteToken") or {}
        if str(base.get("address") or "") != mint:
            continue
        is_sol = (
            str(quote.get("address") or "") == WRAPPED_SOL
            or str(quote.get("symbol") or "").upper() == "SOL"
        )
        if not is_sol:
            continue
        liquidity = _num((pair.get("liquidity") or {}).get("usd"))
        matches.append((liquidity, pair))
    return max(matches, key=lambda x: x[0])[1] if matches else None


def _best_pair(rows, mint):
    matches = []
    for pair in rows if isinstance(rows, list) else []:
        if str(pair.get("chainId") or "").lower() != "solana":
            continue
        base = pair.get("baseToken") or {}
        if str(base.get("address") or "") != mint:
            continue
        liquidity = _num((pair.get("liquidity") or {}).get("usd"))
        quote = pair.get("quoteToken") or {}
        is_sol = str(quote.get("address") or "") == WRAPPED_SOL or str(quote.get("symbol") or "").upper() == "SOL"
        matches.append((liquidity + (1e12 if is_sol else 0), pair))
    return max(matches, key=lambda x: x[0])[1] if matches else None


async def _load_x_recent_search(session, bucket, stats):
    bearer = (os.getenv("X_BEARER_TOKEN") or os.getenv("X_API_BEARER_TOKEN") or os.getenv("TWITTER_BEARER_TOKEN") or os.getenv("BEARER_TOKEN") or "").strip()
    if not bearer:
        stats["x_recent_search"] = "disabled_no_X_BEARER_TOKEN"
        return
    accounts = _csv_env("SNIPER_DISCOVERY_X_ACCOUNTS", DEFAULT_X_ACCOUNTS)
    from_query = " OR ".join(f"from:{account}" for account in accounts)
    query = f"({from_query}) (solana OR pump OR token OR CA OR mint) -is:retweet"
    try:
        raw = await _json(
            session, "https://api.x.com/2/tweets/search/recent",
            headers={"Authorization": "Bearer " + bearer},
            params={"query": query, "max_results": "100",
                    "tweet.fields": "created_at,author_id,entities"},
        )
        rows = raw.get("data") or []
        for item in rows:
            text = str(item.get("text") or "")
            author = str(item.get("author_id") or "")
            for mint in set(MINT_RE.findall(text)):
                _remember(bucket, mint, "x_recent_search", {
                    "post_id": str(item.get("id") or ""),
                    "author_id": author,
                    "excerpt": text[:500],
                })
        stats["x_recent_search"] = len(rows)
    except Exception as exc:
        stats["x_recent_search"] = 0
        log.info("[Discovery] X recent search unavailable (%s)", type(exc).__name__)


async def _load_birdeye_tokens(session, bucket, stats):
    key = os.getenv("BIRDEYE_API_KEY", "").strip()
    if not key:
        stats["birdeye_tokenlist"] = "disabled_no_BIRDEYE_API_KEY"
        return
    try:
        raw = await _json(
            session, "https://public-api.birdeye.so/defi/v3/token/list",
            headers={"X-API-KEY": key, "x-chain": "solana"},
            params={"sort_by": "volume_24h_change_percent", "sort_type": "desc",
                    "min_liquidity": "5000", "min_trade_24h_count": "20", "limit": "50"},
        )
        data = (raw.get("data") or {}) if isinstance(raw, dict) else {}
        rows = data.get("items") or data.get("tokens") or []
        for item in rows:
            _remember(bucket, str(item.get("address") or ""), "birdeye_tokenlist", {
                "symbol": str(item.get("symbol") or "")[:24],
                "name": str(item.get("name") or "")[:96],
                "volume_24h_usd": _num(item.get("v24hUSD")),
            })
        stats["birdeye_tokenlist"] = len(rows)
    except Exception as exc:
        stats["birdeye_tokenlist"] = 0
        log.info("[Discovery] Birdeye unavailable (%s)", type(exc).__name__)


def _best_pair(rows, mint):
    matches = []
    for pair in rows if isinstance(rows, list) else []:
        if str(pair.get("chainId") or "").lower() != "solana":
            continue
        base = pair.get("baseToken") or {}
        if str(base.get("address") or "") != mint:
            continue
        liquidity = _num((pair.get("liquidity") or {}).get("usd"))
        quote = pair.get("quoteToken") or {}
        is_sol = str(quote.get("address") or "") == WRAPPED_SOL or str(quote.get("symbol") or "").upper() == "SOL"
        matches.append((liquidity + (1e12 if is_sol else 0), pair))
    return max(matches, key=lambda x: x[0])[1] if matches else None

def _best_sol_pair(rows, mint):
    """Return only SOL-quoted pairs so priceNative is always denominated in SOL."""
    matches = []
    for pair in rows if isinstance(rows, list) else []:
        if str(pair.get("chainId") or "").lower() != "solana":
            continue
        base = pair.get("baseToken") or {}
        quote = pair.get("quoteToken") or {}
        if str(base.get("address") or "") != mint:
            continue
        is_sol = (
            str(quote.get("address") or "") == WRAPPED_SOL
            or str(quote.get("symbol") or "").upper() == "SOL"
        )
        if not is_sol:
            continue
        liquidity = _num((pair.get("liquidity") or {}).get("usd"))
        matches.append((liquidity, pair))
    return max(matches, key=lambda x: x[0])[1] if matches else None


async def _enrich_candidates(session, bucket):
    mints = list(bucket.keys())[:MAX_MINTS]
    enriched = []
    for offset in range(0, len(mints), 25):
        batch = mints[offset:offset + 25]
        try:
            rows = await _json(session, f"{DEX_API}/tokens/v1/solana/{','.join(batch)}")
        except Exception as exc:
            log.info("[Discovery] DexScreener enrichment batch unavailable (%s)", type(exc).__name__)
            continue
        for mint in batch:
            pair = _best_pair(rows, mint)
            if not pair:
                continue
            base = pair.get("baseToken") or {}
            quote = pair.get("quoteToken") or {}
            volume = pair.get("volume") or {}
            txns = pair.get("txns") or {}
            m5 = txns.get("m5") or {}
            changes = pair.get("priceChange") or {}
            source_row = bucket[mint]
            details = source_row["details"]
            enriched.append({
                "mint": mint,
                "token_name": str(base.get("name") or "")[:96],
                "token_symbol": str(base.get("symbol") or "")[:24],
                "pair_address": str(pair.get("pairAddress") or "")[:128],
                "dex_id": str(pair.get("dexId") or "")[:48],
                "quote_mint": str(quote.get("address") or "")[:64],
                "price_usd": _num(pair.get("priceUsd"), None),
                "liquidity_usd": _num((pair.get("liquidity") or {}).get("usd")),
                "volume_m5_usd": _num(volume.get("m5")),
                "volume_h1_usd": _num(volume.get("h1")),
                "buys_m5": int(_num(m5.get("buys"))),
                "sells_m5": int(_num(m5.get("sells"))),
                "change_m5_pct": _num(changes.get("m5")),
                "market_cap_usd": _num(pair.get("marketCap"), None),
                "source_keys": sorted(source_row["sources"]),
                "source_details": details,
                "source_mentions": len(source_row["sources"]),
            })
    return enriched


async def social_discovery_worker(launch_enabled, supabase_request, dex_mint_queues,
                                  feed_state, *, shard_count=2):
    """Collect published token addresses, enrich them, and observe trades in Shadow only."""
    timeout = ClientTimeout(total=22, connect=6)
    headers = {"User-Agent": "ZombieCash-SocialDiscovery/1.0", "accept": "application/json"}
    last_x_poll = 0.0
    log.info("[Discovery] Social & Listing Shadow worker scheduled")
    while True:
        if not launch_enabled.is_set():
            feed_state["discoveryStatus"] = "waiting_for_sniper_opt_in"
            try:
                await asyncio.wait_for(launch_enabled.wait(), timeout=10)
            except asyncio.TimeoutError:
                continue
        try:
            bucket = {}
            stats = {}
            async with ClientSession(timeout=timeout, headers=headers) as session:
                await _load_dex_sources(session, bucket, stats)
                await _load_gecko_new_pools(session, bucket, stats)
                await _load_telegram_rss(session, bucket, stats)
                if time.monotonic() - last_x_poll >= 120:
                    await _load_x_recent_search(session, bucket, stats)
                    last_x_poll = time.monotonic()
                await _load_birdeye_tokens(session, bucket, stats)
                rows = await _enrich_candidates(session, bucket)
            if rows:
                await supabase_request(
                    "POST", "rpc/sniper_discovery_upsert_batch",
                    payload={"p_rows": rows},
                )
                refreshed = await supabase_request(
                    "POST", "rpc/sniper_discovery_refresh_metrics", payload={}
                )
                try:
                    smart_money = await supabase_request(
                        "POST", "rpc/sniper_smart_money_refresh", payload={}
                    )
                    smart_money_status = "shadow_collecting"
                except Exception as exc:
                    # Smart Money is an auxiliary observer; its failure must not
                    # interrupt existing discovery, DEX subscriptions or Sniper feeds.
                    smart_money = {}
                    smart_money_status = "unavailable"
                    log.info("[SmartMoney] Shadow refresh unavailable (%s)", type(exc).__name__)
                queued = 0
                now_ms = int(time.time() * 1000)
                for row in rows:
                    mint = row["mint"]
                    index = shrine_socket_shard_index(mint, shard_count)
                    queue = dex_mint_queues[index]
                    if enqueue_fresh_launch_mint(queue, mint, now_ms, feed_state):
                        queued += 1
                feed_state["discoveryStatus"] = "shadow_collecting"
                feed_state["discoveryLastAt"] = now_ms
                feed_state["discoverySources"] = stats
                feed_state["discoveryMintsSeen"] = len(bucket)
                feed_state["discoveryCandidatesStored"] = len(rows)
                feed_state["discoverySubscriptionsQueued"] = queued
                feed_state["discoveryMetricsUpdated"] = int(refreshed or 0) if isinstance(refreshed, (int, float)) else refreshed
                feed_state["smartMoneyStatus"] = smart_money_status
                feed_state["smartMoneyLastAt"] = now_ms
                feed_state["smartMoneyMetrics"] = smart_money if isinstance(smart_money, dict) else {}
                log.info("[Discovery] Shadow sweep sources=%s mints=%s enriched=%s queued=%s smart_money=%s",
                         len(stats), len(bucket), len(rows), queued,
                         smart_money if isinstance(smart_money, dict) else "ok")
            else:
                # Keep wallet history scoring current even during sweeps with no
                # newly enriched tokens; active candidates may still be trading.
                try:
                    smart_money = await supabase_request(
                        "POST", "rpc/sniper_smart_money_refresh", payload={}
                    )
                    feed_state["smartMoneyStatus"] = "shadow_collecting"
                    feed_state["smartMoneyLastAt"] = int(time.time() * 1000)
                    feed_state["smartMoneyMetrics"] = smart_money if isinstance(smart_money, dict) else {}
                except Exception as exc:
                    feed_state["smartMoneyStatus"] = "unavailable"
                    log.info("[SmartMoney] Shadow refresh unavailable (%s)", type(exc).__name__)
                feed_state["discoveryStatus"] = "no_enriched_candidates"
                feed_state["discoverySources"] = stats
                feed_state["discoveryMintsSeen"] = len(bucket)
                log.info("[Discovery] Shadow sweep no enriched candidates; source_mints=%s", len(bucket))
                try:
                    smart_money = await supabase_request(
                        "POST", "rpc/sniper_smart_money_refresh", payload={}
                    )
                    feed_state["smartMoneyStatus"] = "shadow_collecting"
                    feed_state["smartMoneyLastAt"] = int(time.time() * 1000)
                    feed_state["smartMoneyMetrics"] = smart_money if isinstance(smart_money, dict) else {}
                except Exception as exc:
                    feed_state["smartMoneyStatus"] = "unavailable"
                    log.info("[SmartMoney] Shadow refresh unavailable (%s)", type(exc).__name__)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            feed_state["discoveryStatus"] = "error"
            feed_state["discoveryLastError"] = type(exc).__name__
            log.warning("[Discovery] Shadow sweep failed (%s)", type(exc).__name__)
        try:
            await _run_smart_money_shadow_positions(supabase_request, feed_state)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.info("[SmartMoney Shadow] position sweep unavailable (%s)", type(exc).__name__)
        try:
            await _run_smart_money_shadow_positions(supabase_request, feed_state)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.info("[SmartMoney Shadow] position sweep unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(POLL_SECONDS)



async def _smart_money_shadow_prices(session, mints):
    prices = {}
    unique = list(dict.fromkeys(str(m) for m in mints if MINT_RE.fullmatch(str(m or ""))))
    for offset in range(0, len(unique), 25):
        batch = unique[offset:offset + 25]
        try:
            rows = await _json(session, f"{DEX_API}/tokens/v1/solana/{','.join(batch)}")
        except Exception as exc:
            log.info("[SmartMoney Shadow] price batch unavailable (%s)", type(exc).__name__)
            continue
        for mint in batch:
            pair = _best_sol_pair(rows, mint)
            if not pair:
                continue
            price = _num(pair.get("priceNative"))
            if price > 0:
                prices[mint] = price
    return prices


async def _run_smart_money_shadow_positions(supabase_request, feed_state):
    """Paper-only Smart Money copier: signal entries, independent SL/TP/trailing exits."""
    from datetime import datetime, timezone, timedelta

    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(seconds=90)).isoformat()
    signals = await supabase_request(
        "GET", "sniper_smart_money_copy_signals",
        params={
            "status": "eq.shadow_only",
            "event_at": f"gte.{cutoff}",
            "order": "event_at.asc",
            "limit": "100",
        },
    )
    opened = await supabase_request(
        "GET", "sniper_smart_money_shadow_positions",
        params={"status": "eq.open", "order": "opened_at.asc", "limit": "500"},
    )
    signals = signals if isinstance(signals, list) else []
    opened = opened if isinstance(opened, list) else []
    open_signatures = {str(p.get("signal_signature")) for p in opened}
    fresh_signals = [
        s for s in signals
        if s.get("signature") and str(s.get("signature")) not in open_signatures
    ]
    mints = list(dict.fromkeys(
        [str(p.get("mint") or "") for p in opened]
        + [str(s.get("mint") or "") for s in fresh_signals]
    ))
    timeout = ClientTimeout(total=18, connect=5)
    async with ClientSession(
        timeout=timeout,
        headers={"User-Agent": "ZombieCash-SmartMoney-Shadow/1.0", "accept": "application/json"},
    ) as session:
        prices = await _smart_money_shadow_prices(session, mints)

    entries = 0
    exits = 0
    # New wallet BUY signals create virtual positions only. The unique signal
    # constraint makes retries idempotent and prevents duplicate shadow entries.
    for signal in fresh_signals:
        mint = str(signal.get("mint") or "")
        price = prices.get(mint, 0)
        if price <= 0:
            continue
        try:
            event_at = datetime.fromisoformat(str(signal.get("event_at")).replace("Z", "+00:00"))
            if (now - event_at).total_seconds() > 90:
                continue
        except Exception:
            continue
        row = {
            "signal_signature": str(signal["signature"]),
            "wallet": str(signal.get("wallet") or ""),
            "mint": mint,
            "virtual_notional_sol": 1.0,
            "entry_price_sol": price,
            "last_price_sol": price,
            "peak_price_sol": price,
            "stop_loss_pct": 30,
            "take_profit_pct": 30,
            "trailing_distance_pct": 15,
            "trailing_armed": False,
            "trailing_stop_price_sol": None,
            "pnl_pct": 0,
            "net_pnl_pct": 0,
            "status": "open",
        }
        try:
            await supabase_request("POST", "sniper_smart_money_shadow_positions", payload=row)
            entries += 1
        except Exception as exc:
            # Duplicate signal_signature is expected when a previous sweep
            # already inserted this virtual position.
            log.debug("[SmartMoney Shadow] entry insert skipped (%s)", type(exc).__name__)

    for position in opened:
        mint = str(position.get("mint") or "")
        price = prices.get(mint, 0)
        entry = _num(position.get("entry_price_sol"))
        peak_old = _num(position.get("peak_price_sol"), entry)
        if price <= 0 or entry <= 0:
            continue
        decision = evaluate_shadow_exit(
            entry, price, peak_old, position.get("trailing_armed"),
            stop_loss_pct=30.0, trailing_trigger_pct=30.0,
            trailing_distance_pct=15.0, fee_rate=0.01,
        )
        reason = decision["exit_reason"]
        patch = {
            "last_price_sol": price,
            "peak_price_sol": decision["peak_price"],
            "pnl_pct": decision["pnl_pct"],
            "net_pnl_pct": decision["net_pnl_pct"],
            "trailing_armed": decision["trailing_armed"],
            "trailing_stop_price_sol": decision["trailing_stop_price"],
            "updated_at": now.isoformat(),
        }
        if reason:
            patch.update({"status": "closed", "exit_reason": reason, "closed_at": now.isoformat()})
            exits += 1
            log.info(
                "[SmartMoney Shadow] exit mint=%s reason=%s pnl_pct=%.2f net_pnl_pct=%.2f",
                mint, reason, decision["pnl_pct"], decision["net_pnl_pct"],
            )
        await supabase_request(
            "PATCH", "sniper_smart_money_shadow_positions",
            params={"id": f"eq.{position['id']}", "status": "eq.open"},
            payload=patch,
        )

    feed_state["smartMoneyShadowOpenPositions"] = max(0, len(opened) + entries - exits)
    feed_state["smartMoneyShadowEntriesLastSweep"] = entries
    feed_state["smartMoneyShadowExitsLastSweep"] = exits
    feed_state["smartMoneyShadowExitPolicy"] = {
        "stop_loss_pct": 30,
        "take_profit_trigger_pct": 30,
        "trailing_distance_pct": 15,
        "mode": "shadow_only",
        "live_execution": False,
    }

async def _enrich_candidates(session, bucket):
    mints = list(bucket.keys())[:MAX_MINTS]
    enriched = []
    for offset in range(0, len(mints), 25):
        batch = mints[offset:offset + 25]
        try:
            rows = await _json(session, f"{DEX_API}/tokens/v1/solana/{','.join(batch)}")
        except Exception as exc:
            log.info("[Discovery] DexScreener enrichment batch unavailable (%s)", type(exc).__name__)
            continue
        for mint in batch:
            pair = _best_pair(rows, mint)
            if not pair:
                continue
            base = pair.get("baseToken") or {}
            quote = pair.get("quoteToken") or {}
            volume = pair.get("volume") or {}
            txns = pair.get("txns") or {}
            m5 = txns.get("m5") or {}
            changes = pair.get("priceChange") or {}
            source_row = bucket[mint]
            details = source_row["details"]
            enriched.append({
                "mint": mint,
                "token_name": str(base.get("name") or "")[:96],
                "token_symbol": str(base.get("symbol") or "")[:24],
                "pair_address": str(pair.get("pairAddress") or "")[:128],
                "dex_id": str(pair.get("dexId") or "")[:48],
                "quote_mint": str(quote.get("address") or "")[:64],
                "price_usd": _num(pair.get("priceUsd"), None),
                "liquidity_usd": _num((pair.get("liquidity") or {}).get("usd")),
                "volume_m5_usd": _num(volume.get("m5")),
                "volume_h1_usd": _num(volume.get("h1")),
                "buys_m5": int(_num(m5.get("buys"))),
                "sells_m5": int(_num(m5.get("sells"))),
                "change_m5_pct": _num(changes.get("m5")),
                "market_cap_usd": _num(pair.get("marketCap"), None),
                "source_keys": sorted(source_row["sources"]),
                "source_details": details,
                "source_mentions": len(source_row["sources"]),
            })
    return enriched


async def social_discovery_worker(launch_enabled, supabase_request, dex_mint_queues,
                                  feed_state, *, shard_count=2):
    """Collect published token addresses, enrich them, and observe trades in Shadow only."""
    timeout = ClientTimeout(total=22, connect=6)
    headers = {"User-Agent": "ZombieCash-SocialDiscovery/1.0", "accept": "application/json"}
    last_x_poll = 0.0
    log.info("[Discovery] Social & Listing Shadow worker scheduled")
    while True:
        if not launch_enabled.is_set():
            feed_state["discoveryStatus"] = "waiting_for_sniper_opt_in"
            try:
                await asyncio.wait_for(launch_enabled.wait(), timeout=10)
            except asyncio.TimeoutError:
                continue
        try:
            bucket = {}
            stats = {}
            async with ClientSession(timeout=timeout, headers=headers) as session:
                await _load_dex_sources(session, bucket, stats)
                await _load_gecko_new_pools(session, bucket, stats)
                await _load_telegram_rss(session, bucket, stats)
                if time.monotonic() - last_x_poll >= 120:
                    await _load_x_recent_search(session, bucket, stats)
                    last_x_poll = time.monotonic()
                await _load_birdeye_tokens(session, bucket, stats)
                rows = await _enrich_candidates(session, bucket)
            if rows:
                stored = await supabase_request(
                    "POST", "rpc/sniper_discovery_ingest_batch",
                    payload={"p_rows": rows},
                )
                queued = 0
                now_ms = int(time.time() * 1000)
                now_mono = time.monotonic()
                # Persist every enriched address, but only subscribe to the strongest 30
                # per sweep; avoid re-queuing the same mint every 45 seconds.
                ranked_rows = sorted(
                    rows,
                    key=lambda item: (
                        _num(item.get("liquidity_usd")),
                        _num(item.get("volume_h1_usd")),
                        int(item.get("buys_m5") or 0),
                        len(item.get("source_keys") or []),
                    ),
                    reverse=True,
                )
                for mint, until in list(_DISCOVERY_SUBSCRIPTION_UNTIL.items()):
                    if until <= now_mono:
                        _DISCOVERY_SUBSCRIPTION_UNTIL.pop(mint, None)
                for row in ranked_rows:
                    if queued >= DISCOVERY_SUBSCRIPTION_BATCH:
                        break
                    mint = row["mint"]
                    if _DISCOVERY_SUBSCRIPTION_UNTIL.get(mint, 0) > now_mono:
                        continue
                    index = shrine_socket_shard_index(mint, shard_count)
                    queue = dex_mint_queues[index]
                    if enqueue_fresh_launch_mint(queue, mint, now_ms, feed_state):
                        _DISCOVERY_SUBSCRIPTION_UNTIL[mint] = now_mono + DISCOVERY_SUBSCRIPTION_TTL_SECONDS
                        queued += 1
                feed_state["discoveryStatus"] = "shadow_collecting"
                feed_state["discoveryLastAt"] = now_ms
                feed_state["discoverySources"] = stats
                feed_state["discoveryMintsSeen"] = len(bucket)
                feed_state["discoveryCandidatesStored"] = len(rows)
                feed_state["discoverySubscriptionsQueued"] = queued
                feed_state["discoveryMetricsUpdated"] = int(stored or 0) if isinstance(stored, (int, float)) else stored
                try:
                    smart_money = await supabase_request(
                        "POST", "rpc/sniper_smart_money_refresh", payload={}
                    )
                    feed_state["smartMoneyStatus"] = "shadow_collecting"
                    feed_state["smartMoneyLastAt"] = now_ms
                    feed_state["smartMoneyMetrics"] = smart_money if isinstance(smart_money, dict) else {}
                except Exception as exc:
                    feed_state["smartMoneyStatus"] = "unavailable"
                    log.info("[SmartMoney] Shadow refresh unavailable (%s)", type(exc).__name__)
                log.info("[Discovery] Shadow sweep sources=%s mints=%s enriched=%s queued=%s",
                         len(stats), len(bucket), len(rows), queued)
            else:
                feed_state["discoveryStatus"] = "no_enriched_candidates"
                feed_state["discoverySources"] = stats
                feed_state["discoveryMintsSeen"] = len(bucket)
                log.info("[Discovery] Shadow sweep no enriched candidates; source_mints=%s", len(bucket))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            feed_state["discoveryStatus"] = "error"
            feed_state["discoveryLastError"] = type(exc).__name__
            log.warning("[Discovery] Shadow sweep failed (%s)", type(exc).__name__)
        await asyncio.sleep(POLL_SECONDS)


async def _discovery_pair_prices(session, mints):
    prices = {}
    unique = list(dict.fromkeys(str(m) for m in mints if MINT_RE.fullmatch(str(m or ""))))
    for offset in range(0, len(unique), 25):
        batch = unique[offset:offset + 25]
        try:
            rows = await _json(session, f"{DEX_API}/tokens/v1/solana/{','.join(batch)}")
        except Exception as exc:
            log.info("[Discovery Paper] price batch unavailable (%s)", type(exc).__name__)
            continue
        for mint in batch:
            pair = _best_pair(rows, mint)
            if not pair:
                continue
            price = _num(pair.get("priceNative"))
            if price > 0:
                prices[mint] = {
                    "price_sol": price,
                    "price_usd": _num(pair.get("priceUsd")),
                    "liquidity_usd": _num((pair.get("liquidity") or {}).get("usd")),
                    "volume_h1_usd": _num((pair.get("volume") or {}).get("h1")),
                    "buys_m5": int(_num(((pair.get("txns") or {}).get("m5") or {}).get("buys"))),
                    "sells_m5": int(_num(((pair.get("txns") or {}).get("m5") or {}).get("sells"))),
                    "change_m5_pct": _num((pair.get("priceChange") or {}).get("m5")),
                    "pair_address": str(pair.get("pairAddress") or "")[:128],
                }
    return prices


async def discovery_paper_worker(supabase_request):
    """Independent paper execution for C; reads live DEX risk settings but never submits orders."""
    timeout = ClientTimeout(total=18, connect=5)
    log.info("[Discovery Paper] worker started (poll=120s, source=Shadow C)")
    while True:
        try:
            snapshots = await supabase_request(
                "POST", "rpc/sniper_discovery_paper_snapshot", payload={}
            )
            snapshots = snapshots if isinstance(snapshots, list) else []
            active = [x for x in snapshots if x.get("enabled") is True]
            if active:
                async with ClientSession(
                    timeout=timeout,
                    headers={"User-Agent": "ZombieCash-DiscoveryPaper/1.0", "accept": "application/json"},
                ) as session:
                    for settings in active:
                        try:
                            telegram_id = int(settings["telegram_id"])
                            opened = settings.get("open_positions") or []
                            candidates = settings.get("eligible_candidates") or []
                            if not isinstance(opened, list):
                                opened = []
                            if not isinstance(candidates, list):
                                candidates = []
                            by_mint = {str(x.get("mint")): x for x in candidates if x.get("mint")}
                            open_mints = {str(x.get("mint")) for x in opened if x.get("mint")}
                            all_mints = list(dict.fromkeys(
                                list(open_mints) + list(by_mint.keys())
                            ))
                            prices = await _discovery_pair_prices(session, all_mints)
                            fee_rate = min(0.05, max(0.0, _num(settings.get("paper_fee_bps"), 100) / 10000))
                            network_fee = max(0.0, _num(settings.get("paper_network_fee_sol"), 0.00005))
                            take_profit = max(0.1, _num(settings.get("take_profit_pct"), 10))
                            stop_loss = max(0.1, _num(settings.get("stop_loss_pct"), 50))

                            for position in opened:
                                mint = str(position.get("mint") or "")
                                mark = prices.get(mint)
                                if not mark:
                                    continue
                                price = mark["price_sol"]
                                quantity = _num(position.get("token_quantity"))
                                invested = _num(position.get("buy_amount_sol"))
                                if price <= 0 or quantity <= 0 or invested <= 0:
                                    continue
                                net_sale = quantity * price * (1.0 - fee_rate) - network_fee
                                pnl = net_sale - invested
                                pnl_pct = pnl / invested * 100.0
                                reason = "target" if pnl_pct >= take_profit else ("stop" if pnl_pct <= -stop_loss else None)
                                patch = {
                                    "last_price_sol": price, "net_pnl_sol": pnl,
                                    "net_pnl_pct": pnl_pct, "last_metrics": mark,
                                    "updated_at": datetime.now(timezone.utc).isoformat(),
                                }
                                if reason:
                                    patch.update({
                                        "status": "closed", "exit_reason": reason,
                                        "closed_at": datetime.now(timezone.utc).isoformat(),
                                    })
                                await supabase_request(
                                    "PATCH", "sniper_discovery_paper_positions",
                                    params={"id": f"eq.{position['id']}", "status": "eq.open"},
                                    payload=patch,
                                )
                                if reason:
                                    open_mints.discard(mint)
                                    log.info("[Discovery Paper] exit user=%s mint=%s reason=%s pnl_pct=%.2f",
                                             telegram_id, mint, reason, pnl_pct)

                            max_open = max(1, min(6, int(_num(settings.get("max_open_positions"), 6))))
                            amount = max(0.0001, min(0.002, _num(settings.get("buy_amount_sol"), 0.002)))
                            slots = max(0, max_open - len(open_mints))
                            now = datetime.now(timezone.utc).isoformat()
                            for mint, candidate in by_mint.items():
                                if slots <= 0:
                                    break
                                mark = prices.get(mint)
                                if mint in open_mints or not mark:
                                    continue
                                last_seen = str(candidate.get("last_seen_at") or "")
                                if not last_seen:
                                    continue
                                try:
                                    age = (datetime.now(timezone.utc)
                                           - datetime.fromisoformat(last_seen.replace("Z", "+00:00"))).total_seconds()
                                except Exception:
                                    continue
                                if age > 180:
                                    continue
                                entry = mark["price_sol"]
                                if entry <= 0:
                                    continue
                                quantity = amount * (1.0 - fee_rate) / entry
                                row = {
                                    "telegram_id": telegram_id, "mint": mint,
                                    "token_symbol": candidate.get("token_symbol"),
                                    "token_name": candidate.get("token_name"),
                                    "buy_amount_sol": amount, "entry_price_sol": entry,
                                    "last_price_sol": entry, "token_quantity": quantity,
                                    "net_pnl_sol": 0, "net_pnl_pct": 0, "status": "open",
                                    "source_keys": candidate.get("source_keys") or [],
                                    "entry_metrics": candidate, "last_metrics": mark,
                                    "opened_at": now, "updated_at": now,
                                }
                                try:
                                    await supabase_request(
                                        "POST", "sniper_discovery_paper_positions", payload=row
                                    )
                                    open_mints.add(mint)
                                    slots -= 1
                                    log.info("[Discovery Paper] entry user=%s mint=%s symbol=%s amount=%.4f SOL",
                                             telegram_id, mint, candidate.get("token_symbol"), amount)
                                except Exception as exc:
                                    log.info("[Discovery Paper] entry skipped mint=%s (%s)",
                                             mint, type(exc).__name__)
                        except Exception as exc:
                            log.warning("[Discovery Paper] user sweep failed (%s)", type(exc).__name__)
            await asyncio.sleep(120)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("[Discovery Paper] sweep failed (%s)", type(exc).__name__)
            await asyncio.sleep(60)




async def _smart_money_shadow_prices(session, mints):
    prices = {}
    unique = list(dict.fromkeys(str(m) for m in mints if MINT_RE.fullmatch(str(m or ""))))
    for offset in range(0, len(unique), 25):
        batch = unique[offset:offset + 25]
        try:
            rows = await _json(session, f"{DEX_API}/tokens/v1/solana/{','.join(batch)}")
        except Exception as exc:
            log.info("[SmartMoney Shadow] price batch unavailable (%s)", type(exc).__name__)
            continue
        for mint in batch:
            pair = _best_sol_pair(rows, mint)
            if not pair:
                continue
            price = _num(pair.get("priceNative"))
            if price > 0:
                prices[mint] = price
    return prices


async def _run_smart_money_shadow_positions(supabase_request, feed_state):
    """Paper-only Smart Money copier: signal entries, independent SL/TP/trailing exits."""
    from datetime import datetime, timezone, timedelta

    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(seconds=180)).isoformat()
    signals = await supabase_request(
        "GET", "sniper_smart_money_copy_signals",
        params={
            "status": "eq.shadow_only",
            "event_at": f"gte.{cutoff}",
            "order": "event_at.asc",
            "limit": "100",
        },
    )
    opened = await supabase_request(
        "GET", "sniper_smart_money_shadow_positions",
        params={"status": "eq.open", "order": "opened_at.asc", "limit": "500"},
    )
    signals = signals if isinstance(signals, list) else []
    opened = opened if isinstance(opened, list) else []
    open_signatures = {str(p.get("signal_signature")) for p in opened}
    fresh_signals = [
        s for s in signals
        if s.get("signature") and str(s.get("signature")) not in open_signatures
    ]
    mints = list(dict.fromkeys(
        [str(p.get("mint") or "") for p in opened]
        + [str(s.get("mint") or "") for s in fresh_signals]
    ))
    timeout = ClientTimeout(total=18, connect=5)
    async with ClientSession(
        timeout=timeout,
        headers={"User-Agent": "ZombieCash-SmartMoney-Shadow/1.0", "accept": "application/json"},
    ) as session:
        prices = await _smart_money_shadow_prices(session, mints)

    entries = 0
    exits = 0
    # New wallet BUY signals create virtual positions only. The unique signal
    # constraint makes retries idempotent and prevents duplicate shadow entries.
    for signal in fresh_signals:
        mint = str(signal.get("mint") or "")
        price = prices.get(mint, 0)
        if price <= 0:
            continue
        try:
            event_at = datetime.fromisoformat(str(signal.get("event_at")).replace("Z", "+00:00"))
            if (now - event_at).total_seconds()  > 180:
                continue
        except Exception:
            continue
        row = {
            "signal_signature": str(signal["signature"]),
            "wallet": str(signal.get("wallet") or ""),
            "mint": mint,
            "virtual_notional_sol": 1.0,
            "entry_price_sol": price,
            "last_price_sol": price,
            "peak_price_sol": price,
            "stop_loss_pct": 30,
            "take_profit_pct": 30,
            "trailing_distance_pct": 15,
            "trailing_armed": False,
            "trailing_stop_price_sol": None,
            "pnl_pct": 0,
            "net_pnl_pct": 0,
            "status": "open",
        }
        try:
            await supabase_request("POST", "sniper_smart_money_shadow_positions", payload=row)
            entries += 1
        except Exception as exc:
            # Duplicate signal_signature is expected when a previous sweep
            # already inserted this virtual position.
            log.debug("[SmartMoney Shadow] entry insert skipped (%s)", type(exc).__name__)

    for position in opened:
        mint = str(position.get("mint") or "")
        price = prices.get(mint, 0)
        entry = _num(position.get("entry_price_sol"))
        peak_old = _num(position.get("peak_price_sol"), entry)
        if price <= 0 or entry <= 0:
            continue
        decision = evaluate_shadow_exit(
            entry, price, peak_old, position.get("trailing_armed"),
            stop_loss_pct=30.0, trailing_trigger_pct=30.0,
            trailing_distance_pct=15.0, fee_rate=0.01,
        )
        reason = decision["exit_reason"]
        patch = {
            "last_price_sol": price,
            "peak_price_sol": decision["peak_price"],
            "pnl_pct": decision["pnl_pct"],
            "net_pnl_pct": decision["net_pnl_pct"],
            "trailing_armed": decision["trailing_armed"],
            "trailing_stop_price_sol": decision["trailing_stop_price"],
            "updated_at": now.isoformat(),
        }
        if reason:
            patch.update({"status": "closed", "exit_reason": reason, "closed_at": now.isoformat()})
            exits += 1
            log.info(
                "[SmartMoney Shadow] exit mint=%s reason=%s pnl_pct=%.2f net_pnl_pct=%.2f",
                mint, reason, decision["pnl_pct"], decision["net_pnl_pct"],
            )
        await supabase_request(
            "PATCH", "sniper_smart_money_shadow_positions",
            params={"id": f"eq.{position['id']}", "status": "eq.open"},
            payload=patch,
        )

    feed_state["smartMoneyShadowOpenPositions"] = max(0, len(opened) + entries - exits)
    feed_state["smartMoneyShadowEntriesLastSweep"] = entries
    feed_state["smartMoneyShadowExitsLastSweep"] = exits
    feed_state["smartMoneyShadowExitPolicy"] = {
        "stop_loss_pct": 30,
        "take_profit_trigger_pct": 30,
        "trailing_distance_pct": 15,
        "mode": "shadow_only",
        "live_execution": False,
    }