from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import datetime, timezone
from aiohttp import ClientSession, ClientTimeout

log = logging.getLogger("zombcash.sniper.boost_paper")
DEX_API = "https://api.dexscreener.com"
POLL_SECONDS = 30
MAX_BOOSTS = 60
WRAPPED_SOL = "So11111111111111111111111111111111111111112"


def _num(value, default=0.0):
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def _rank_pair(pair):
    quote = pair.get("quoteToken") or {}
    if quote.get("symbol") != "SOL" and quote.get("address") != WRAPPED_SOL:
        return -1.0
    return _num((pair.get("liquidity") or {}).get("usd"), -1.0)


async def _load_boost_candidates(session, extra_mints=None):
    async with session.get(f"{DEX_API}/token-boosts/latest/v1") as response:
        response.raise_for_status()
        raw = await response.json(content_type=None)
    boosts = [x for x in raw if isinstance(x, dict)
              and str(x.get("chainId") or "").lower() == "solana"
              and x.get("tokenAddress")] if isinstance(raw, list) else []
    boost_by_mint = {str(x["tokenAddress"]): x for x in boosts}
    mints = list(dict.fromkeys([*(str(x["tokenAddress"]) for x in boosts), *(str(x) for x in (extra_mints or []))]))[:MAX_BOOSTS + 100]
    pairs = {}
    for offset in range(0, len(mints), 30):
        batch = mints[offset:offset + 30]
        async with session.get(f"{DEX_API}/tokens/v1/solana/{','.join(batch)}") as response:
            response.raise_for_status()
            rows = await response.json(content_type=None)
        for pair in rows if isinstance(rows, list) else []:
            if pair.get("chainId") != "solana" or _rank_pair(pair) < 0:
                continue
            mint = str((pair.get("baseToken") or {}).get("address") or "")
            if mint not in batch:
                continue
            if mint not in pairs or _rank_pair(pair) > _rank_pair(pairs[mint]):
                pairs[mint] = pair
    result = []
    for mint in mints:
        boost = boost_by_mint.get(mint, {})
        pair = pairs.get(mint)
        if not pair:
            continue
        base = pair.get("baseToken") or {}
        price = _num(pair.get("priceNative"))
        if price <= 0:
            continue
        volume = pair.get("volume") or {}
        txns = pair.get("txns") or {}
        m5 = txns.get("m5") or {}
        m15 = txns.get("m15") or {}
        changes = pair.get("priceChange") or {}
        item = {
            "mint": mint, "symbol": str(base.get("symbol") or "TOKEN")[:24],
            "name": str(base.get("name") or "")[:96], "priceSol": price,
            "volume5mUsd": _num(volume.get("m5")),
            "volume15mUsd": _num(volume.get("m15")),
            "buys5m": int(_num(m5.get("buys"))), "sells5m": int(_num(m5.get("sells"))),
            "buys15m": int(_num(m15.get("buys"))), "sells15m": int(_num(m15.get("sells"))),
            "priceChange5mPct": _num(changes.get("m5"), -999),
            "priceChange15mPct": _num(changes.get("m15"), -999),
            "boostTotal": _num(boost.get("totalAmount") or boost.get("amount")),
            "observedAt": time.time(),
            "source_keys": ["dexscreener:token_boosts_latest"] if mint in boost_by_mint
                           else ["dexscreener:token_pairs_refresh"],
            "source_details": {
                "provider": "dexscreener",
                "endpoint": "/token-boosts/latest/v1" if mint in boost_by_mint
                            else "/tokens/v1/solana",
                "boost_total": _num(boost.get("totalAmount") or boost.get("amount"))
                               if mint in boost_by_mint else None,
            },
        }
        result.append(item)
    result.sort(key=lambda x: (x["volume5mUsd"], x["volume15mUsd"],
                               x["buys5m"] + x["sells5m"], x["boostTotal"]), reverse=True)
    return result


def _entry_signal(item, minimum_buys):
    buys, sells = item["buys5m"], item["sells5m"]
    # No socials or liquidity gate: the Boost strategy uses observable live momentum.
    return (item["priceSol"] > 0 and item["volume5mUsd"] > 0
            and buys >= minimum_buys and buys > sells
            and item["priceChange5mPct"] > 0)


async def _rest(supabase_request, method, table, *, params=None, payload=None):
    return await supabase_request(method, table, params=params, payload=payload)


async def _process_user(settings, candidates, supabase_request, active_user_ids=None):
    telegram_id = int(settings["telegram_id"])
    params = {"select": "*", "telegram_id": f"eq.{telegram_id}",
              "status": "eq.open", "order": "opened_at.asc", "limit": "100"}
    opened = await _rest(supabase_request, "GET", "boost_paper_positions", params=params)
    opened = opened if isinstance(opened, list) else []
    by_mint = {str(x.get("mint")): x for x in candidates}
    fee_rate = min(0.5, max(0.0, _num(settings.get("paper_fee_bps"), 100) / 10000))
    network_fee = max(0.0, _num(settings.get("paper_network_fee_sol"), 0.00005))
    take_profit = max(0.1, _num(settings.get("take_profit_pct"), 12))
    stop_loss = max(0.1, _num(settings.get("stop_loss_pct"), 15))
    # Mark and close every open Boost position using a fresh DexScreener response.
    for position in opened:
        if active_user_ids is not None and str(telegram_id) not in active_user_ids:
            return
        item = by_mint.get(str(position.get("mint")))
        if not item:
            continue
        price = item["priceSol"]
        qty = _num(position.get("token_quantity"))
        invested = _num(position.get("buy_amount_sol"))
        if price <= 0 or qty <= 0 or invested <= 0:
            continue
        gross = qty * price
        net_sale = gross * (1.0 - fee_rate) - network_fee
        net_pnl = net_sale - invested - network_fee
        net_pct = net_pnl / invested * 100.0
        reason = "target" if net_pct >= take_profit else ("stop" if net_pct <= -stop_loss else None)
        patch = {"last_price_sol": price, "net_pnl_sol": net_pnl, "net_pnl_pct": net_pct,
                 "last_metrics": item, "updated_at": datetime.now(timezone.utc).isoformat()}
        if reason:
            patch.update({"status": "closed", "exit_reason": reason, "closed_at": datetime.now(timezone.utc).isoformat()})
        await _rest(supabase_request, "PATCH", "boost_paper_positions",
                    params={"id": f"eq.{position['id']}", "status": "eq.open"}, payload=patch)

    # Re-read after exits so slots released in this sweep can be reused safely.
    opened = await _rest(supabase_request, "GET", "boost_paper_positions", params=params)
    opened = opened if isinstance(opened, list) else []
    open_mints = {str(x.get("mint")) for x in opened}
    max_open = max(1, min(20, int(_num(settings.get("max_open_positions"), 2))))
    max_trade = max(0.001, _num(settings.get("buy_amount_sol"), 0.02))
    min_buys = max(1, min(100, int(_num(settings.get("min_buy_count"), 4))))
    available_slots = max(0, max_open - len(opened))
    if not available_slots:
        return
    for item in candidates:
        if active_user_ids is not None and str(telegram_id) not in active_user_ids:
            return
        if available_slots <= 0:
            break
        mint = item["mint"]
        if mint in open_mints or not _entry_signal(item, min_buys):
            continue
        amount = max_trade
        qty = amount * (1.0 - fee_rate) / item["priceSol"]
        row = {
            "telegram_id": telegram_id, "mint": mint,
            "token_symbol": item["symbol"], "token_name": item["name"],
            "buy_amount_sol": amount, "entry_price_sol": item["priceSol"],
            "last_price_sol": item["priceSol"], "token_quantity": qty,
            "net_pnl_sol": 0, "net_pnl_pct": 0, "status": "open",
            "source_keys": item.get("source_keys") or [],
            "source_attribution": {
                "source_keys": item.get("source_keys") or [],
                "source_details": item.get("source_details") or {},
                "strategy": "boost_paper",
                "source_status": "attributed",
            },
            "entry_metrics": item, "last_metrics": item,
        }
        try:
            await _rest(supabase_request, "POST", "boost_paper_positions", payload=row)
            open_mints.add(mint)
            available_slots -= 1
            log.info("Boost Paper entry user=%s mint=%s symbol=%s amount=%s SOL",
                     telegram_id, mint, item["symbol"], amount)
        except Exception as exc:
            # Unique open-mint index is the final idempotency guard across worker races.
            log.info("Boost Paper entry skipped user=%s mint=%s (%s)",
                     telegram_id, mint, type(exc).__name__)


async def boost_paper_worker(supabase_request, stop_event: asyncio.Event | None = None, active_user_ids=None):
    """Independent DexScreener momentum Paper engine; only serves users explicitly launched in the dashboard."""
    stop_event = stop_event or asyncio.Event()
    active_user_ids = active_user_ids if active_user_ids is not None else set()
    timeout = ClientTimeout(total=18, connect=5)
    log.info("Boost Paper worker started on explicit dashboard request (poll=%ss)", POLL_SECONDS)
    while not stop_event.is_set():
        try:
            active_ids = sorted({str(int(value)) for value in active_user_ids})
            if not active_ids:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=POLL_SECONDS)
                except asyncio.TimeoutError:
                    pass
                continue
            settings = await _rest(
                supabase_request, "GET", "boost_paper_settings",
                params={"select": "telegram_id,enabled,mode,take_profit_pct,stop_loss_pct,buy_amount_sol,"
                                 "max_open_positions,min_buy_count,paper_fee_bps,paper_network_fee_sol",
                        "enabled": "eq.true", "mode": "eq.paper",
                        "telegram_id": "in.(" + ",".join(active_ids) + ")", "limit": "1000"},
            )
            settings = settings if isinstance(settings, list) else []
            if settings:
                active_ids = [str(int(row["telegram_id"])) for row in settings]
                open_mints = []
                for user_id in active_ids:
                    rows = await _rest(
                        supabase_request, "GET", "boost_paper_positions",
                        params={"select": "mint", "telegram_id": "eq." + user_id,
                                "status": "eq.open", "limit": "100"},
                    )
                    open_mints.extend(str(row.get("mint")) for row in rows if row.get("mint"))
                async with ClientSession(timeout=timeout,
                                         headers={"User-Agent": "ZombieCash-BoostPaper/1.0"}) as session:
                    candidates = await _load_boost_candidates(session, extra_mints=open_mints)
                for user_settings in settings:
                    user_id = str(int(user_settings["telegram_id"]))
                    if user_id not in active_user_ids:
                        continue
                    try:
                        await _process_user(user_settings, candidates, supabase_request, active_user_ids)
                    except Exception as exc:
                        if any(marker in str(exc).lower() for marker in ("supabase network backoff active", "supabase timeout backoff active", "supabase temporarily unavailable")):
                            log.debug("Boost Paper user sweep paused by shared Supabase circuit breaker")
                        else:
                            log.warning("Boost Paper user sweep failed (%s)", type(exc).__name__)
        except Exception as exc:
            if any(marker in str(exc).lower() for marker in ("supabase network backoff active", "supabase timeout backoff active", "supabase temporarily unavailable")):
                log.debug("Boost Paper sweep paused by shared Supabase circuit breaker")
            else:
                log.warning("Boost Paper sweep unavailable (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=POLL_SECONDS)
        except asyncio.TimeoutError:
            pass
    log.info("Boost Paper worker stopped")
