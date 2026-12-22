"""Neon-backed Smart Money Shadow Copier.

Supabase remains a read-only upstream signal bridge because the same qualified
Smart Money signals also feed the guarded Live Sniper candidate mux. All copier
position state and simulated execution are stored only in Neon.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from smart_money_shadow_policy import evaluate_shadow_exit
from smart_money_neon_ingest import NEON_SMART_MONEY_RUNTIME_ENABLED

log = logging.getLogger("zombcash.sniper.smart_money_neon")
DEX_API = "https://api.dexscreener.com"
WRAPPED_SOL = "So11111111111111111111111111111111111111112"
MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
POLL_SECONDS = 60
SIGNAL_MAX_AGE_SECONDS = 180
POSITION_LIMIT = 500
BATCH_MINTS = 25
DEFAULT_NOTIONAL_SOL = 1.0
STOP_LOSS_PCT = 30.0
TRAILING_TRIGGER_PCT = 30.0
TRAILING_DISTANCE_PCT = 15.0
FEE_RATE = 0.01

SIGNAL_INSERT_SQL = """
INSERT INTO analytics.smart_money_copy_signals
    (signature, wallet, mint, event_at, wallet_score, wallet_win_rate,
     market_liquidity_usd, market_volume_h1_usd, status, source_created_at)
VALUES ($1,$2,$3,$4,$5,$6,$7,$8,'shadow_only',$9)
ON CONFLICT (signature) DO NOTHING
"""

POSITION_INSERT_SQL = """
INSERT INTO analytics.smart_money_shadow_positions
    (signal_signature, wallet, mint, virtual_notional_sol,
     entry_price_sol, last_price_sol, peak_price_sol,
     stop_loss_pct, take_profit_pct, trailing_distance_pct,
     trailing_armed, trailing_stop_price_sol, pnl_pct, net_pnl_pct,
     status, execution_mode)
VALUES ($1,$2,$3,$4,$5,$5,$5,$6,$7,$8,FALSE,NULL,0,0,'open','paper')
ON CONFLICT (signal_signature) DO NOTHING
"""


def _number(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if result == result and abs(result) != float("inf") else default
    except (TypeError, ValueError):
        return default


def _timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _paper_mode_enabled() -> bool:
    return os.getenv("SMART_MONEY_SHADOW_MODE", "paper").strip().lower() == "paper"


def _fresh_signal(signal: dict, now: datetime) -> bool:
    signature = str(signal.get("signature") or "").strip()
    mint = str(signal.get("mint") or "").strip()
    event_at = _timestamp(signal.get("event_at"))
    if not signature or not MINT_RE.fullmatch(mint) or event_at is None:
        return False
    age = (now - event_at).total_seconds()
    return -30 <= age <= SIGNAL_MAX_AGE_SECONDS


async def _fetch_json(session: Any, url: str) -> Any:
    async with session.get(url) as response:
        response.raise_for_status()
        return await response.json()


async def _fetch_sol_prices(session: Any, mints: list[str]) -> dict[str, float]:
    prices: dict[str, float] = {}
    unique = list(dict.fromkeys(m for m in mints if MINT_RE.fullmatch(m)))
    for offset in range(0, len(unique), BATCH_MINTS):
        batch = unique[offset:offset + BATCH_MINTS]
        try:
            rows = await _fetch_json(session, f"{DEX_API}/tokens/v1/solana/{','.join(batch)}")
        except Exception as exc:
            log.info("[SmartMoney Neon] price batch unavailable (%s)", type(exc).__name__)
            continue
        if not isinstance(rows, list):
            continue
        for mint in batch:
            matches = []
            for pair in rows:
                if not isinstance(pair, dict) or str(pair.get("chainId") or "").lower() != "solana":
                    continue
                base = pair.get("baseToken") or {}
                quote = pair.get("quoteToken") or {}
                if str(base.get("address") or "") != mint:
                    continue
                if (str(quote.get("address") or "") != WRAPPED_SOL
                        and str(quote.get("symbol") or "").upper() != "SOL"):
                    continue
                price = _number(pair.get("priceNative"))
                if price > 0:
                    liquidity = _number((pair.get("liquidity") or {}).get("usd"))
                    matches.append((liquidity, price))
            if matches:
                prices[mint] = max(matches, key=lambda item: item[0])[1]
    return prices


async def _read_source_enabled(pool) -> bool:
    async with pool.acquire() as conn:
        return bool(await conn.fetchval(
            "SELECT enabled FROM analytics.smart_money_shadow_settings WHERE singleton=TRUE"
        ))


async def _copy_recent_signals(pool, now: datetime) -> list[dict]:
    cutoff = now - timedelta(seconds=SIGNAL_MAX_AGE_SECONDS)
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT signature, wallet, mint, event_at, wallet_score, wallet_win_rate,
                   market_liquidity_usd, market_volume_h1_usd, status, source_created_at
            FROM analytics.smart_money_copy_signals
            WHERE status='shadow_only' AND event_at >= $1
            ORDER BY event_at ASC
            LIMIT 200
            """,
            cutoff,
        )
    return [dict(row) for row in rows if _fresh_signal(dict(row), now)]


async def _run_paper_sweep(pool, feed_state: dict) -> dict[str, int]:
    from aiohttp import ClientSession, ClientTimeout

    now = datetime.now(timezone.utc)
    source_enabled = False
    try:
        source_enabled = await _read_source_enabled(pool)
        feed_state["smartMoneyStatus"] = "shadow_collecting" if source_enabled else "disabled"
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        feed_state["smartMoneyStatus"] = "settings_unavailable"
        log.warning("[SmartMoney Neon] source setting unavailable; new entries paused (%s)",
                    type(exc).__name__)

    signals = []
    if source_enabled:
        try:
            signals = await _copy_recent_signals(pool, now)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("[SmartMoney Neon] Neon signal read failed (%s)", type(exc).__name__)

    async with pool.acquire() as conn:
        opened = await conn.fetch(
            """
            SELECT id, signal_signature, wallet, mint, entry_price_sol,
                   peak_price_sol, trailing_armed
            FROM analytics.smart_money_shadow_positions
            WHERE status='open'
            ORDER BY opened_at ASC
            LIMIT $1
            """,
            POSITION_LIMIT,
        )

    mints = list(dict.fromkeys(
        [str(row.get("mint") or "") for row in opened]
        + [str(row.get("mint") or "") for row in signals]
    ))
    timeout = ClientTimeout(total=18, connect=5)
    async with ClientSession(
        timeout=timeout,
        headers={"User-Agent": "ZombieCash-SmartMoney-Neon-Paper/1.0", "accept": "application/json"},
    ) as session:
        prices = await _fetch_sol_prices(session, mints)

    entries = 0
    exits = 0
    for signal in signals:
        mint = str(signal.get("mint") or "")
        price = prices.get(mint, 0.0)
        if price <= 0 or not _fresh_signal(signal, now):
            continue
        event_at = _timestamp(signal.get("event_at"))
        if event_at is None:
            continue
        async with pool.acquire() as conn:
            result = await conn.execute(
                POSITION_INSERT_SQL,
                str(signal["signature"]),
                str(signal.get("wallet") or ""),
                mint,
                _number(os.getenv("SMART_MONEY_SHADOW_NOTIONAL_SOL"), DEFAULT_NOTIONAL_SOL),
                price,
                STOP_LOSS_PCT,
                TRAILING_TRIGGER_PCT,
                TRAILING_DISTANCE_PCT,
            )
        if result.endswith(" 1"):
            entries += 1

    for position in opened:
        mint = str(position["mint"])
        price = prices.get(mint, 0.0)
        entry = _number(position["entry_price_sol"])
        peak_old = _number(position["peak_price_sol"], entry)
        if price <= 0 or entry <= 0:
            continue
        decision = evaluate_shadow_exit(
            entry, price, peak_old, position["trailing_armed"],
            stop_loss_pct=STOP_LOSS_PCT,
            trailing_trigger_pct=TRAILING_TRIGGER_PCT,
            trailing_distance_pct=TRAILING_DISTANCE_PCT,
            fee_rate=FEE_RATE,
        )
        reason = decision.get("exit_reason")
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE analytics.smart_money_shadow_positions
                SET last_price_sol=$2, peak_price_sol=$3, pnl_pct=$4,
                    net_pnl_pct=$5, trailing_armed=$6, trailing_stop_price_sol=$7,
                    status=CASE WHEN $8::text IS NULL THEN status ELSE 'closed' END,
                    exit_reason=CASE WHEN $8::text IS NULL THEN exit_reason ELSE $8 END,
                    closed_at=CASE WHEN $8::text IS NULL THEN closed_at ELSE $9 END,
                    updated_at=$9
                WHERE id=$1 AND status='open'
                """,
                position["id"],
                price,
                _number(decision.get("peak_price"), peak_old),
                _number(decision.get("pnl_pct")),
                _number(decision.get("net_pnl_pct")),
                bool(decision.get("trailing_armed")),
                decision.get("trailing_stop_price"),
                reason,
                now,
            )
        if reason:
            exits += 1

    async with pool.acquire() as conn:
        open_count = await conn.fetchval(
            "SELECT count(*) FROM analytics.smart_money_shadow_positions WHERE status='open'"
        )
        source_observations = await conn.fetchval(
            """
            SELECT count(*) FROM analytics.smart_money_native_observations
            WHERE event_at >= now() - interval '30 days'
            """
        )
        qualified_wallets = await conn.fetchval(
            "SELECT count(*) FROM analytics.smart_money_native_wallet_scores WHERE qualified=TRUE"
        )
        await conn.execute(
            """
            INSERT INTO analytics.smart_money_shadow_test_runs
                (source_observations, qualified_wallets, copy_signals,
                 positions_opened, positions_closed, errors, mode, details)
            VALUES ($1,$2,$3,$4,$5,0,'paper',$6::jsonb)
            """,
            int(source_observations or 0), int(qualified_wallets or 0),
            len(signals), entries, exits,
            json.dumps({
                "source_enabled": source_enabled,
                "open_positions": int(open_count),
                "observation_window_days": 30,
                "metrics_source": "neon_native_tables",
            }),
        )

    feed_state["smartMoneyShadowOpenPositions"] = int(open_count)
    feed_state["smartMoneyShadowEntriesLastSweep"] = entries
    feed_state["smartMoneyShadowExitsLastSweep"] = exits
    feed_state["smartMoneyShadowStorage"] = "neon"
    feed_state["smartMoneyShadowMode"] = "paper"
    feed_state["smartMoneyShadowLastAt"] = int(time.time() * 1000)
    feed_state["smartMoneyShadowExitPolicy"] = {
        "stop_loss_pct": STOP_LOSS_PCT,
        "take_profit_trigger_pct": TRAILING_TRIGGER_PCT,
        "trailing_distance_pct": TRAILING_DISTANCE_PCT,
        "fee_rate_each_side": FEE_RATE,
        "mode": "paper",
        "live_execution": False,
    }
    return {"signals": len(signals), "entries": entries, "exits": exits, "open": int(open_count)}


async def smart_money_neon_shadow_worker(feed_state: dict) -> None:
    """Neon polling is disabled; retain existing virtual positions without updates."""
    if not NEON_SMART_MONEY_RUNTIME_ENABLED:
        feed_state["smartMoneyShadowStatus"] = "disabled_historical_only"
        feed_state["smartMoneyShadowStorage"] = "historical_only"
        log.info("[SmartMoney Neon] polling disabled; historical data retained")
        return
    dsn = (os.getenv("NEON_DATABASE_URL") or "").strip()
    if not dsn:
        feed_state["smartMoneyShadowStatus"] = "disabled_no_neon_database_url"
        feed_state["smartMoneyShadowStorage"] = "neon_not_configured"
        log.info("[SmartMoney Neon] disabled: NEON_DATABASE_URL is not configured")
        return
    if os.getenv("SMART_MONEY_SHADOW_ENABLED", "true").strip().lower() in {"0", "false", "off", "no"}:
        feed_state["smartMoneyShadowStatus"] = "disabled_by_config"
        return
    if not _paper_mode_enabled():
        feed_state["smartMoneyShadowStatus"] = "blocked_non_paper_mode"
        log.error("[SmartMoney Neon] refused to start: only SMART_MONEY_SHADOW_MODE=paper is allowed")
        return
    try:
        import asyncpg
    except Exception as exc:
        feed_state["smartMoneyShadowStatus"] = "dependency_missing"
        log.error("[SmartMoney Neon] asyncpg unavailable (%s)", type(exc).__name__)
        return

    while True:
        pool = None
        try:
            pool = await asyncpg.create_pool(
                dsn=dsn,
                min_size=1,
                max_size=2,
                command_timeout=12,
                statement_cache_size=0,
                server_settings={"application_name": "zombcash-smart-money-shadow-paper"},
            )
            feed_state["smartMoneyShadowStatus"] = "connected"
            while True:
                started = time.monotonic()
                try:
                    result = await _run_paper_sweep(pool, feed_state)
                    feed_state["smartMoneyShadowStatus"] = "ok"
                    feed_state["smartMoneyShadowLastResult"] = result
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    feed_state["smartMoneyShadowStatus"] = "partial_error"
                    log.warning("[SmartMoney Neon] paper sweep failed (%s)", type(exc).__name__)
                elapsed = time.monotonic() - started
                await asyncio.sleep(max(1, POLL_SECONDS - elapsed))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            feed_state["smartMoneyShadowStatus"] = "reconnecting"
            log.warning("[SmartMoney Neon] connection unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(60)
        finally:
            if pool is not None:
                await pool.close()


async def smart_money_neon_signal_bridge_worker(supabase_request, feed_state: dict) -> None:
    """Disabled: do not copy new signals into the historical Neon store."""
    if not NEON_SMART_MONEY_RUNTIME_ENABLED:
        feed_state["smartMoneyNeonBridgeStatus"] = "disabled_historical_only"
        return
    dsn = (os.getenv("NEON_DATABASE_URL") or "").strip()
    if not dsn or os.getenv("SMART_MONEY_SHADOW_ENABLED", "true").strip().lower() in {"0", "false", "off", "no"}:
        return
    try:
        import asyncpg
    except Exception as exc:
        log.error("[SmartMoney Bridge] asyncpg unavailable (%s)", type(exc).__name__)
        return
    while True:
        pool = None
        try:
            pool = await asyncpg.create_pool(
                dsn=dsn, min_size=1, max_size=1, command_timeout=12,
                statement_cache_size=0,
                server_settings={"application_name": "zombcash-smart-money-signal-bridge"},
            )
            while True:
                try:
                    enabled = os.getenv("SMART_MONEY_SHADOW_ENABLED", "true").strip().lower() not in {"0", "false", "off", "no"}
                    async with pool.acquire() as conn:
                        await conn.execute(
                            """INSERT INTO analytics.smart_money_shadow_settings(singleton,enabled,updated_at)
                               VALUES(TRUE,$1,now())
                               ON CONFLICT(singleton) DO UPDATE SET enabled=EXCLUDED.enabled,updated_at=now()""",
                            enabled,
                        )
                    if enabled:
                        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=SIGNAL_MAX_AGE_SECONDS)).isoformat()
                        rows = await supabase_request(
                            "GET", "sniper_smart_money_copy_signals",
                            params={
                                "select": "signature,wallet,mint,event_at,wallet_score,wallet_win_rate,market_liquidity_usd,market_volume_h1_usd,status,created_at",
                                "status": "eq.shadow_only", "event_at": f"gte.{cutoff}",
                                "order": "event_at.asc", "limit": "200",
                            },
                        )
                        if isinstance(rows, list) and rows:
                            async with pool.acquire() as conn:
                                async with conn.transaction():
                                    for row in rows:
                                        event_at = _timestamp(row.get("event_at"))
                                        if event_at is None or not _fresh_signal(row, datetime.now(timezone.utc)):
                                            continue
                                        await conn.execute(
                                            """INSERT INTO analytics.smart_money_copy_signals
                                               (signature,wallet,mint,event_at,wallet_score,wallet_win_rate,
                                                market_liquidity_usd,market_volume_h1_usd,status,source_created_at)
                                               VALUES($1,$2,$3,$4,$5,$6,$7,$8,'shadow_only',$9)
                                               ON CONFLICT(signature) DO NOTHING""",
                                            str(row["signature"]), str(row.get("wallet") or ""),
                                            str(row["mint"]), event_at, _number(row.get("wallet_score")),
                                            _number(row.get("wallet_win_rate")),
                                            _number(row.get("market_liquidity_usd")),
                                            _number(row.get("market_volume_h1_usd")),
                                            _timestamp(row.get("created_at")),
                                        )
                    feed_state["smartMoneyNeonBridgeStatus"] = "ok"
                    feed_state["smartMoneyNeonBridgeLastAt"] = int(time.time() * 1000)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    feed_state["smartMoneyNeonBridgeStatus"] = "error"
                    log.warning("[SmartMoney Bridge] sync failed (%s)", type(exc).__name__)
                await asyncio.sleep(120)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            feed_state["smartMoneyNeonBridgeStatus"] = "reconnecting"
            log.warning("[SmartMoney Bridge] Neon unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(60)
        finally:
            if pool is not None:
                await pool.close()
