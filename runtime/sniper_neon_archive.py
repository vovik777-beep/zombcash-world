"""Best-effort, read-only Supabase -> Neon archive for Sniper analytics.

This module reads public analytics tables only. It never writes to Supabase and
is never awaited by live BUY/SELL workers.
"""
from __future__ import annotations

import asyncio
import logging
import os
import json
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

log = logging.getLogger("zombcash.sniper.neon_archive")
BATCH_SIZE = 250
DEFAULT_INTERVAL = 300

# Each tuple is (source column, Neon destination column).
TABLES = {
    "sniper_discovery_candidates": {
        "target": "sniper_discovery_snapshots",
        "order": "updated_at",
        "mapping": tuple((name, name) for name in (
            "mint", "token_name", "token_symbol", "pair_address", "dex_id", "quote_mint",
            "price_usd", "liquidity_usd", "volume_m5_usd", "volume_h1_usd",
            "buys_m5", "sells_m5", "change_m5_pct", "market_cap_usd", "source_keys",
            "source_details", "source_mentions", "independent_buyers_5m",
            "independent_buyers_15m", "buy_sol_5m", "sell_sol_5m",
            "max_buyer_share_5m", "shadow_eligible", "shadow_score", "status",
            "first_seen_at", "last_seen_at", "last_trade_at",
        )) + (("updated_at", "source_updated_at"),),
        "conflict": None,
        "snapshot": True,
        "key": "mint",
        "source_time": "updated_at",
        "target_time": "source_updated_at",
    },
    "sniper_smart_money_trade_observations": {
        "target": "smart_money_trade_observations", "order": "received_at",
        "mapping": tuple((name, name) for name in (
            "signature", "mint", "trader", "side", "sol_amount", "token_amount",
            "event_at", "received_at", "source",
        )),
        "conflict": "signature", "key": "signature",
        "source_time": "received_at", "target_time": "received_at",
    },
    "sniper_smart_money_wallet_scores": {
        "target": "smart_money_wallet_scores", "order": "updated_at",
        "mapping": tuple((name, name) for name in (
            "wallet", "closed_mints", "winning_mints", "losing_mints",
            "estimated_realized_pnl_sol", "win_rate", "score", "qualified", "last_trade_at",
        )) + (("updated_at", "source_updated_at"),),
        "conflict": "wallet", "key": "wallet",
        "source_time": "updated_at", "target_time": "source_updated_at",
    },
    "sniper_smart_money_copy_signals": {
        "target": "smart_money_copy_signals", "order": "created_at",
        "mapping": tuple((name, name) for name in (
            "signature", "wallet", "mint", "event_at", "wallet_score", "wallet_win_rate",
            "market_liquidity_usd", "market_volume_h1_usd", "status",
        )) + (("created_at", "source_created_at"),),
        "conflict": "signature", "key": "signature",
        "source_time": "created_at", "target_time": "source_created_at",
    },
}


def _archive_enabled() -> bool:
    return bool(os.getenv("NEON_DATABASE_URL", "").strip())


def _clean_interval(value: Any) -> int:
    try:
        return max(60, min(3600, int(value)))
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL


def _insert_sql(spec: dict) -> str:
    mapping = spec["mapping"]
    target_columns = [target for _, target in mapping]
    binds = [f"${i}" for i in range(1, len(mapping) + 1)]
    if spec.get("snapshot"):
        target_columns.append("captured_at")
        binds.append("now()")
    names = ", ".join(target_columns)
    values = ", ".join(binds)
    conflict = spec.get("conflict")
    if not conflict:
        return f"INSERT INTO analytics.{spec['target']} ({names}) VALUES ({values})"
    updates = [
        f"{column}=EXCLUDED.{column}" for column in target_columns
        if column != conflict
    ]
    if spec.get("snapshot"):
        updates.append("captured_at=now()")
    return (
        f"INSERT INTO analytics.{spec['target']} ({names}) VALUES ({values}) "
        f"ON CONFLICT ({conflict}) DO UPDATE SET {', '.join(updates)}"
    )


_TIMESTAMP_COLUMNS = {
    "updated_at", "event_at", "received_at", "created_at",
    "first_seen_at", "last_seen_at", "last_trade_at",
}


def _adapt_value(column: str, value: Any) -> Any:
    """Convert PostgREST JSON values to asyncpg's native parameter types."""
    if value is None:
        return None
    if column in _TIMESTAMP_COLUMNS and isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    if column == "source_details" and isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    return value


async def archive_once(supabase_request: Callable[..., Awaitable[Any]], pool) -> dict[str, int]:
    """Read bounded public analytics tables and idempotently archive them."""
    totals: dict[str, int] = {}
    for source, spec in TABLES.items():
        mapping = spec["mapping"]
        source_columns = [source_column for source_column, _ in mapping]
        try:
            # Resume by a stable (timestamp, primary-key) cursor stored in Neon.
            async with pool.acquire() as conn:
                cursor = await conn.fetchrow(
                    f'SELECT {spec["target_time"]} AS ts, {spec["key"]} AS item_key '
                    f'FROM analytics.{spec["target"]} '
                    f'WHERE {spec["target_time"]} IS NOT NULL '
                    f'ORDER BY {spec["target_time"]} DESC, {spec["key"]} DESC LIMIT 1'
                )
            params = {
                "select": ",".join(source_columns),
                "order": f'{spec["source_time"]}.asc,{spec["key"]}.asc',
                "limit": str(BATCH_SIZE),
            }
            if cursor and cursor["ts"] is not None:
                stamp = cursor["ts"].isoformat()
                key = str(cursor["item_key"])
                params["or"] = (
                    f'({spec["source_time"]}.gt.{stamp},'
                    f'and({spec["source_time"]}.eq.{stamp},{spec["key"]}.gt.{key}))'
                )
            rows = await supabase_request("GET", source, params=params)
            if not isinstance(rows, list) or not rows:
                totals[source] = 0
                continue
            sql = _insert_sql(spec)
            async with pool.acquire() as conn:
                async with conn.transaction():
                    for row in rows:
                        if isinstance(row, dict):
                            await conn.execute(sql, *(_adapt_value(name, row.get(name)) for name in source_columns))
            totals[source] = len(rows)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            totals[source] = -1
            log.warning("[Sniper] Neon archive source=%s failed (%s)", source, type(exc).__name__)
    return totals


async def neon_analytics_archive_worker(supabase_request, feed_state: dict) -> None:
    """Optional archive loop with reconnect; Neon failures never affect trading."""
    if not _archive_enabled():
        feed_state["neonArchiveStatus"] = "disabled_no_connection"
        return
    try:
        import asyncpg
    except Exception as exc:
        feed_state["neonArchiveStatus"] = "dependency_missing"
        log.warning("[Sniper] Neon archive disabled: asyncpg unavailable (%s)", type(exc).__name__)
        return

    interval = _clean_interval(os.getenv("NEON_ARCHIVE_INTERVAL_SECONDS", DEFAULT_INTERVAL))
    while True:
        pool = None
        try:
            pool = await asyncpg.create_pool(
                dsn=os.environ["NEON_DATABASE_URL"], min_size=1, max_size=2,
                command_timeout=12,
                server_settings={"application_name": "zombcash-sniper-analytics-archive"},
            )
            feed_state["neonArchiveStatus"] = "connected"
            while True:
                started = datetime.now(timezone.utc)
                counts = await archive_once(supabase_request, pool)
                feed_state["neonArchiveLastRunAt"] = started.isoformat()
                feed_state["neonArchiveRows"] = counts
                feed_state["neonArchiveStatus"] = (
                    "ok" if all(value >= 0 for value in counts.values()) else "partial"
                )
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            feed_state["neonArchiveStatus"] = "retrying"
            log.warning("[Sniper] Neon archive worker unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(60)
        finally:
            if pool is not None:
                await pool.close()
