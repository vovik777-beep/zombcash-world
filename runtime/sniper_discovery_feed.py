from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import deque
from datetime import datetime, timezone
from urllib.parse import quote

from aiohttp import ClientSession, ClientTimeout

from shrine_trade_feed import enqueue_fresh_launch_mint, shrine_socket_shard_index
from smart_money_shadow_policy import evaluate_shadow_exit

log = logging.getLogger("zombcash.sniper.discovery")
DEX_API = "https://api.dexscreener.com"
GECKO_API = "https://api.geckoterminal.com/api/v2"
POLL_SECONDS = 120
GMGN_FAST_POLL_SECONDS = 25
GMGN_FAST_MAX_MINTS = 25
GMGN_RETRY_SECONDS = 60
MAX_MINTS = 180
MINT_RE = re.compile(r"(?<![1-9A-HJ-NP-Za-km-z])[1-9A-HJ-NP-Za-km-z]{32,44}(?![1-9A-HJ-NP-Za-km-z])")
WRAPPED_SOL = "So11111111111111111111111111111111111111112"

_DISCOVERY_SUBSCRIPTION_UNTIL: dict[str, float] = {}
DISCOVERY_SUBSCRIPTION_TTL_SECONDS = 600
DISCOVERY_SUBSCRIPTION_BATCH = 30
DISCOVERY_SUBSCRIPTION_WINDOW_SECONDS = 120
_GMGN_SUBSCRIPTION_TIMES = deque()
_OTHER_SUBSCRIPTION_TIMES = deque()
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

def _source_enabled(name: str, default: bool = True) -> bool:
    """Per-source kill switch. Values 0/false/off/disabled turn a feed off."""
    raw = os.getenv(name, str(default)).strip().lower()
    return raw not in {"0", "false", "no", "off", "disabled"}


def _remember(bucket, mint, source, detail=None):
    if not MINT_RE.fullmatch(str(mint or "")):
        return
    row = bucket.setdefault(mint, {"sources": set(), "details": {}})
    row["sources"].add(source)
    if detail:
        previous = row["details"].get(source) or {}
        if not previous.get("source_message_at") or str(detail.get("source_message_at") or "") >= str(previous["source_message_at"]):
            row["details"][source] = detail


async def _json(session, url, *, headers=None, params=None):
    async with session.get(url, headers=headers, params=params) as response:
        if response.status == 429:
            raise RuntimeError("provider_rate_limited")
        response.raise_for_status()
        return await response.json(content_type=None)


async def _load_dex_sources(session, bucket, stats):
    global DEX_SOURCE_BACKOFF_UNTIL
    endpoints = tuple(
        (source, url) for source, url, switch in (
            ("dex_latest_boost", f"{DEX_API}/token-boosts/latest/v1", "SNIPER_SOURCE_DEX_LATEST_BOOST"),
            ("dex_top_boost", f"{DEX_API}/token-boosts/top/v1", "SNIPER_SOURCE_DEX_TOP_BOOST"),
            ("dex_latest_ads", f"{DEX_API}/ads/latest/v1", "SNIPER_SOURCE_DEX_LATEST_ADS"),
        ) if _source_enabled(switch)
    )
    for source, _url, switch in (
        ("dex_latest_boost", "", "SNIPER_SOURCE_DEX_LATEST_BOOST"),
        ("dex_top_boost", "", "SNIPER_SOURCE_DEX_TOP_BOOST"),
        ("dex_latest_ads", "", "SNIPER_SOURCE_DEX_LATEST_ADS"),
    ):
        if not _source_enabled(switch):
            stats[source] = "disabled"
    if not endpoints:
        return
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
        switch = "SNIPER_SOURCE_TELEGRAM_" + re.sub(r"[^A-Z0-9]+", "_", channel.upper()).strip("_")
        if not _source_enabled(switch):
            stats["telegram:" + channel] = "disabled"
            continue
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

async def _load_gmgn_events(supabase_request, bucket, stats):
    """Merge fresh GMGN Telegram event alerts into the shared discovery candidate bucket."""
    # The hot worker only revisits the recent recovery window; old messages
    # must not repeatedly refresh a candidate's last_seen_at.
    lookback_minutes = max(2, min(5, int(_num(os.getenv("SNIPER_GMGN_LOOKBACK_MINUTES"), 5))))
    cutoff = datetime.now(timezone.utc).timestamp() - lookback_minutes * 60
    try:
        count = 0
        unique_mints = set()
        setting_rows = await supabase_request(
            "GET", "sniper_smart_money_source_settings",
            params={"select": "enabled,pump_alert_enabled,fdv_surge_enabled,kol_buy_enabled", "singleton": "eq.true", "limit": "1"},
        )
        settings = setting_rows[0] if isinstance(setting_rows, list) and setting_rows else {}
        strategy_events = {
            "pump_alert": {"pump_alert", "pump_completed"},
            "fdv_surge": {"fdv_surge"},
            "smart_money": {"smart_money_fomo", "heavy_bought"},
            "kol_buy": {"kol_buy", "kol_fomo"},
        }
        enabled_strategies = {
            "pump_alert": settings.get("pump_alert_enabled", False) is True,
            "fdv_surge": settings.get("fdv_surge_enabled", False) is True,
            "smart_money": settings.get("enabled", False) is True,
            "kol_buy": settings.get("kol_buy_enabled", False) is True,
        }
        wanted = sorted({kind for name, kinds in strategy_events.items()
                         if enabled_strategies[name] for kind in kinds})
        if not wanted:
            stats["gmgn_telegram"] = 0
            stats["gmgn_unique_mints"] = 0
            return
        rows = await supabase_request(
            "GET", "sniper_gmgn_signal_events",
            params={
                "select": "id,event_source,event_types,mint,source_name,source_message_at,received_at,metrics,telegram_message_id",
                "mint": "not.is.null",
                "event_types": "ov.{" + ",".join(wanted) + "}",
                "received_at": "gte." + datetime.fromtimestamp(cutoff, timezone.utc).isoformat(),
                "order": "received_at.desc",
                "limit": "250",
            },
        )
        for event in rows if isinstance(rows, list) else []:
            mint = str(event.get("mint") or "").strip()
            if not MINT_RE.fullmatch(mint):
                continue
            source_at = event.get("source_message_at") or event.get("received_at")
            try:
                parsed_at = datetime.fromisoformat(str(source_at).replace("Z", "+00:00"))
                if parsed_at.tzinfo is None:
                    parsed_at = parsed_at.replace(tzinfo=timezone.utc)
                if parsed_at.timestamp() < cutoff:
                    continue
            except (TypeError, ValueError):
                continue
            event_types = [str(x).lower() for x in (event.get("event_types") or []) if str(x).strip()]
            metrics = event.get("metrics") if isinstance(event.get("metrics"), dict) else {}
            matched = [name for name, kinds in strategy_events.items()
                       if enabled_strategies[name] and any(kind in event_types for kind in kinds)]
            if not matched:
                continue
            detail = {
                "event_id": event.get("id"),
                "event_types": event_types[:12],
                "source_name": str(event.get("source_name") or "GMGN Telegram")[:180],
                "source_message_at": str(source_at)[:64],
                "telegram_message_id": event.get("telegram_message_id"),
                "metrics": metrics,
            }
            source_keys = {"gmgn_" + name for name in matched}
            source_keys.update("gmgn_" + re.sub(r"[^a-z0-9]+", "_", kind).strip("_")
                               for kind in event_types
                               if any(kind in strategy_events[name] for name in matched))
            for source in source_keys:
                _remember(bucket, mint, source, detail)
            count += 1
            unique_mints.add(mint)
        stats["gmgn_telegram"] = count
        stats["gmgn_unique_mints"] = len(unique_mints)
    except Exception as exc:
        stats["gmgn_telegram"] = "error"
        log.warning("[Discovery] GMGN event import unavailable (%s)", type(exc).__name__)


def _gmgn_fallback_candidate(mint, source_row):
    details = source_row.get("details") or {}
    gmgn_details = [value for key, value in details.items() if key.startswith("gmgn_") and isinstance(value, dict)]
    gmgn_details.sort(key=lambda value: str(value.get("source_message_at") or ""), reverse=True)
    metrics = next((value.get("metrics") for value in gmgn_details if isinstance(value.get("metrics"), dict)), {})
    base = {
        "mint": mint, "token_name": None, "token_symbol": None, "pair_address": None,
        "dex_id": None, "quote_mint": None, "price_usd": None, "liquidity_usd": 0,
        "volume_m5_usd": _num(metrics.get("volume_5m_usd")),
        "volume_h1_usd": 0, "buys_m5": 0, "sells_m5": 0,
        "change_m5_pct": _num(metrics.get("price_change_5m_pct")),
        "market_cap_usd": _num(metrics.get("market_cap_usd"), None),
        "source_keys": sorted(source_row.get("sources") or []),
        "source_details": details, "source_mentions": len(source_row.get("sources") or []),
    }
    return base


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
    matches = []
    for pair in rows if isinstance(rows, list) else []:
        if str(pair.get("chainId") or "").lower() != "solana":
            continue
        base = pair.get("baseToken") or {}
        if str(base.get("address") or "") != mint:
            continue
        quote = pair.get("quoteToken") or {}
        is_sol = str(quote.get("address") or "") == WRAPPED_SOL or str(quote.get("symbol") or "").upper() == "SOL"
        if not is_sol:
            continue
        liquidity = _num((pair.get("liquidity") or {}).get("usd"))
        matches.append((liquidity, pair))
    return max(matches, key=lambda x: x[0])[1] if matches else None


async def _enrich_candidates(session, bucket, *, max_mints=MAX_MINTS):
    global DEX_SOURCE_BACKOFF_UNTIL
    # Prioritise event-driven GMGN candidates so a DexScreener 429 cannot starve them.
    gmgn_mints = [mint for mint, row in bucket.items() if any(key.startswith('gmgn_') for key in row.get('sources', set()))]
    other_mints = [mint for mint in bucket if mint not in set(gmgn_mints)]
    mints = (gmgn_mints + other_mints)[:max_mints]
    enriched = []
    if time.monotonic() < DEX_SOURCE_BACKOFF_UNTIL:
        return [_gmgn_fallback_candidate(mint, bucket[mint]) for mint in gmgn_mints[:max_mints]]
    for offset in range(0, len(mints), 25):
        batch = mints[offset:offset + 25]
        try:
            rows = await _json(session, f"{DEX_API}/tokens/v1/solana/{','.join(batch)}")
        except Exception as exc:
            message = str(exc).lower()
            if "rate_limited" in message or "429" in message:
                DEX_SOURCE_BACKOFF_UNTIL = max(
                    DEX_SOURCE_BACKOFF_UNTIL,
                    time.monotonic() + DEX_SOURCE_BACKOFF_SECONDS,
                )
                log.warning(
                    "[Discovery] DexScreener enrichment rate-limited; pausing discovery source calls for %ss",
                    DEX_SOURCE_BACKOFF_SECONDS,
                )
                break
            log.info("[Discovery] DexScreener enrichment batch unavailable (%s)", type(exc).__name__)
            break
        for mint in batch:
            pair = _best_pair(rows, mint)
            if not pair:
                if any(key.startswith('gmgn_') for key in bucket[mint]['sources']):
                    enriched.append(_gmgn_fallback_candidate(mint, bucket[mint]))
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
    # Always persist fresh GMGN alerts even when DexScreener is rate-limited or has no pair yet.
    existing_mints = {row.get('mint') for row in enriched}
    for mint in mints:
        if mint not in existing_mints and any(key.startswith('gmgn_') for key in bucket[mint]['sources']):
            enriched.append(_gmgn_fallback_candidate(mint, bucket[mint]))
            existing_mints.add(mint)
    return enriched


async def _refresh_smart_money_phases(supabase_request):
    """Keep scoring and ingestion in separate, bounded, sequential RPCs."""
    result = await supabase_request("POST", "rpc/sniper_smart_money_refresh", payload={})
    if not isinstance(result, dict) or result.get("phase") not in {"score", "ingest"}:
        return result  # Compatible with old RPCs and advisory-lock busy responses.
    totals = dict(result)
    counters = ("ingested", "wallets_updated", "signals_created", "pruned_observations")
    last = result
    for _ in range(2):
        if last.get("busy") or totals.get("ingested", 0) >= 3000:
            break
        if last.get("phase") == "ingest" and int(last.get("ingested") or 0) < int(last.get("batch_size") or 1500):
            break
        await asyncio.sleep(0.25)
        last = await supabase_request("POST", "rpc/sniper_smart_money_refresh", payload={})
        if not isinstance(last, dict) or last.get("phase") not in {"score", "ingest"}:
            break
        for key in counters:
            totals[key] = int(totals.get(key) or 0) + int(last.get(key) or 0)
        totals["phase"] = last["phase"]
    return totals


def _queue_discovery_subscriptions(rows, dex_mint_queues, feed_state, shard_count, *, gmgn=False):
    """Preserve the old aggregate subscription budget; reserve capacity for each feed."""
    now_mono = time.monotonic()
    now_ms = int(time.time() * 1000)
    for mint, until in list(_DISCOVERY_SUBSCRIPTION_UNTIL.items()):
        if until <= now_mono:
            _DISCOVERY_SUBSCRIPTION_UNTIL.pop(mint, None)
    for history in (_GMGN_SUBSCRIPTION_TIMES, _OTHER_SUBSCRIPTION_TIMES):
        while history and history[0] <= now_mono - DISCOVERY_SUBSCRIPTION_WINDOW_SECONDS:
            history.popleft()
    history = _GMGN_SUBSCRIPTION_TIMES if gmgn else _OTHER_SUBSCRIPTION_TIMES
    # 20 GMGN + 10 general per 120 seconds: no increase in provider demand.
    per_source_cap = 20 if gmgn else 10
    per_sweep_cap = 6 if gmgn else DISCOVERY_SUBSCRIPTION_BATCH
    queued = 0
    for row in rows:
        if (queued >= per_sweep_cap or len(history) >= per_source_cap
                or len(_GMGN_SUBSCRIPTION_TIMES) + len(_OTHER_SUBSCRIPTION_TIMES) >= DISCOVERY_SUBSCRIPTION_BATCH):
            break
        mint = row["mint"]
        if _DISCOVERY_SUBSCRIPTION_UNTIL.get(mint, 0) > now_mono:
            continue
        index = shrine_socket_shard_index(mint, shard_count)
        if enqueue_fresh_launch_mint(dex_mint_queues[index], mint, now_ms, feed_state):
            _DISCOVERY_SUBSCRIPTION_UNTIL[mint] = now_mono + DISCOVERY_SUBSCRIPTION_TTL_SECONDS
            history.append(now_mono)
            queued += 1
    return queued


def _gmgn_event_key(source_row):
    details = source_row.get("details") or {}
    return tuple(sorted({str(value.get("event_id")) for key, value in details.items()
                         if key.startswith("gmgn_") and isinstance(value, dict) and value.get("event_id") is not None}))


async def _gmgn_fast_worker(launch_enabled, supabase_request, dex_mint_queues, feed_state, *, shard_count):
    """Observe new channel alerts before slow enrichment; keep requests bounded."""
    seen = {}
    fallback_seen = {}
    retry_at = {}
    timeout = ClientTimeout(total=8, connect=4)
    headers = {"User-Agent": "ZombieCash-SocialDiscovery/1.0", "accept": "application/json"}
    while True:
        started = time.monotonic()
        if not launch_enabled.is_set():
            await asyncio.sleep(GMGN_FAST_POLL_SECONDS)
            continue
        if not _source_enabled("GMGN_TG_ENABLED", True):
            feed_state["gmgnFastStatus"] = "disabled"
            await asyncio.sleep(GMGN_FAST_POLL_SECONDS)
            continue
        try:
            bucket, stats = {}, {}
            await _load_gmgn_events(supabase_request, bucket, stats)
            now = time.monotonic()
            for cache in (seen, fallback_seen, retry_at):
                for key, until in list(cache.items()):
                    if until <= now:
                        cache.pop(key, None)
            # Observe eligible-source alerts immediately, before DEX HTTP or database writes.
            queued = _queue_discovery_subscriptions(
                ({"mint": mint} for mint in bucket), dex_mint_queues, feed_state, shard_count, gmgn=True)
            selected = {}
            for mint, source in bucket.items():
                key = (mint, _gmgn_event_key(source))
                if key in seen or retry_at.get(mint, 0) > now:
                    continue
                # During a provider backoff, persist each new alert once (fail-closed).
                if now < DEX_SOURCE_BACKOFF_UNTIL and key in fallback_seen:
                    continue
                selected[mint] = source
                if len(selected) >= GMGN_FAST_MAX_MINTS:
                    break
            if selected:
                async with ClientSession(timeout=timeout, headers=headers) as session:
                    rows = await _enrich_candidates(session, selected, max_mints=GMGN_FAST_MAX_MINTS)
                rows_to_store = []
                for row in rows:
                    mint = row["mint"]
                    key = (mint, _gmgn_event_key(selected[mint]))
                    retry_at[mint] = now + GMGN_RETRY_SECONDS
                    if row.get("pair_address") or key not in fallback_seen:
                        rows_to_store.append(row)
                if rows_to_store:
                    stored = await supabase_request(
                        "POST", "rpc/sniper_discovery_ingest_batch", payload={"p_rows": rows_to_store})
                    for row in rows_to_store:
                        mint = row["mint"]
                        key = (mint, _gmgn_event_key(selected[mint]))
                        if row.get("pair_address"):
                            seen[key] = now + 600
                        else:
                            fallback_seen[key] = now + 600
                else:
                    stored = 0
            else:
                rows_to_store, stored = [], 0
            feed_state["gmgnFastStatus"] = "collecting" if stats.get("gmgn_telegram") != "error" else "unavailable"
            feed_state["gmgnFastLastAt"] = int(time.time() * 1000)
            feed_state["gmgnFastMetrics"] = {**stats, "new_subscriptions": queued,
                "stored": len(rows_to_store), "market_pairs": sum(bool(row.get("pair_address")) for row in rows_to_store)}
            if queued or rows_to_store:
                log.info("[Discovery GMGN] alerts=%s queued=%s stored=%s pairs=%s",
                         len(bucket), queued, len(rows_to_store), feed_state["gmgnFastMetrics"]["market_pairs"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            feed_state["gmgnFastStatus"] = "unavailable"
            log.info("[Discovery GMGN] Fast sweep unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(max(1, GMGN_FAST_POLL_SECONDS - (time.monotonic() - started)))


async def social_discovery_worker(launch_enabled, supabase_request, dex_mint_queues, feed_state, *, shard_count=2):
    tasks = [
        asyncio.create_task(_gmgn_fast_worker(launch_enabled, supabase_request, dex_mint_queues, feed_state, shard_count=shard_count)),
        asyncio.create_task(_general_discovery_worker(launch_enabled, supabase_request, dex_mint_queues, feed_state, shard_count=shard_count)),
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _general_discovery_worker(launch_enabled, supabase_request, dex_mint_queues,
                                  feed_state, *, shard_count=2):
    """Collect published token addresses, enrich them, and observe trades in Shadow only."""
    timeout = ClientTimeout(total=22, connect=6)
    headers = {"User-Agent": "ZombieCash-SocialDiscovery/1.0", "accept": "application/json"}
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
                if _source_enabled("SNIPER_SOURCE_DEXSCREENER", True):
                    await _load_dex_sources(session, bucket, stats)
                else:
                    for key in ("dex_latest_boost", "dex_top_boost", "dex_latest_ads"):
                        stats[key] = "disabled"
                if _source_enabled("SNIPER_SOURCE_TELEGRAM_PUBLIC", True):
                    await _load_telegram_rss(session, bucket, stats)
                else:
                    stats["telegram_public"] = "disabled"
                fast_stats = feed_state.get("gmgnFastMetrics") or {}
                stats["gmgn_telegram"] = fast_stats.get("gmgn_telegram", feed_state.get("gmgnFastStatus", "starting"))
                stats["gmgn_unique_mints"] = fast_stats.get("gmgn_unique_mints", 0)
                rows = await _enrich_candidates(session, bucket)
            if rows:
                stored = await supabase_request(
                    "POST", "rpc/sniper_discovery_ingest_batch",
                    payload={"p_rows": rows},
                )
                now_ms = int(time.time() * 1000)
                ranked_rows = sorted(rows, key=lambda item: (
                    _num(item.get("liquidity_usd")), _num(item.get("volume_h1_usd")),
                    int(item.get("buys_m5") or 0), len(item.get("source_keys") or [])), reverse=True)
                queued = _queue_discovery_subscriptions(ranked_rows, dex_mint_queues, feed_state, shard_count)
                feed_state["discoveryStatus"] = "shadow_collecting"
                feed_state["discoveryLastAt"] = now_ms
                feed_state["discoverySources"] = stats
                feed_state["discoveryMintsSeen"] = len(bucket)
                feed_state["discoveryCandidatesStored"] = len(rows)
                feed_state["discoverySubscriptionsQueued"] = queued
                feed_state["discoveryMetricsUpdated"] = int(stored or 0) if isinstance(stored, (int, float)) else stored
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
        # Smart Money is a separately switchable, shadow-only source.
        try:
            source_settings = await supabase_request(
                "GET", "sniper_smart_money_source_settings",
                params={"select": "enabled", "singleton": "eq.true", "limit": "1"},
            )
            smart_money_enabled = bool(isinstance(source_settings, list) and source_settings and source_settings[0].get("enabled") is True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            smart_money_enabled = False
            feed_state["smartMoneyStatus"] = "settings_unavailable"
            log.warning("[SmartMoney] Source setting unavailable; fail-closed (%s)", type(exc).__name__)
        if not smart_money_enabled:
            feed_state["smartMoneyStatus"] = "disabled"
            feed_state["smartMoneyShadowOpenPositions"] = 0
            feed_state["smartMoneyShadowEntriesLastSweep"] = 0
            feed_state["smartMoneyShadowExitsLastSweep"] = 0
        else:
            try:
                smart_money = await _refresh_smart_money_phases(supabase_request)
                feed_state["smartMoneyStatus"] = "shadow_collecting"
                feed_state["smartMoneyLastAt"] = int(time.time() * 1000)
                feed_state["smartMoneyMetrics"] = smart_money if isinstance(smart_money, dict) else {}
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                feed_state["smartMoneyStatus"] = "unavailable"
                log.info("[SmartMoney] Shadow refresh unavailable (%s)", type(exc).__name__)
            try:
                await _run_smart_money_shadow_positions(supabase_request, feed_state)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.info("[SmartMoney Shadow] position sweep unavailable (%s)", type(exc).__name__)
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

