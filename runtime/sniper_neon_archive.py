"""Best-effort, read-only Supabase -> Neon archive for Sniper analytics.

Neon is an auxiliary archive only. This worker never writes to Supabase and is
never awaited by the live BUY/SELL workers.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

log = logging.getLogger("zombcash.sniper.neon_archive")

BATCH_SIZE = 250
DEFAULT_INTERVAL = 300
TABLES = {
    "sniper_discovery_candidates": {
        "target": "sniper_discovery_snapshots",
        "order": "updated_at",
        "columns": (
            "mint", "token_name", "token_symbol", "pair_address", "dex_id", "quote_mint",
            "price_usd", "liquidity_usd", "volume_m5_usd", "volume_h1_usd",
            "buys_m5", "sells_m5", "change_m5_pct", "market_cap_usd", "source_keys",
            "source_details", "source_mentions", "independent_buyers_5m",
            "independent_buyers_15m", "buy_sol_5m", "sell_sol_5m",
            "max_buyer_share_5m", "shadow_eligible", "shadow_score", "status",
            "first_seen_at", "last_seen_at", "last_trade_at", "updated_at",
        ),
        "conflict": "mint, captured_at",
    },
    "sniper_smart_money_trade_observations": {
        "target": "smart_money_trade_observations",
        "order": "received_at",
        "columns": ("signature", "mint", "trader", "side", "sol_amount",
                    "token_amount", "event_at", "received_at", "source"),
        "conflict": "signature",
    },
    "sniper_smart_money_wallet_scores": {
        "target": "smart_money_wallet_scores",
        "order": "updated_at",
        "columns": ("wallet", "closed_mints", "winning_mints", "losing_mints",
                    "estimated_realized_pnl_sol", "win_rate", "score", "qualified",
                    "last_trade_at", "updated_at"),
        "conflict": "wallet",
    },
    "sniper_smart_money_copy_signals": {
        "target": "smart_money_copy_signals",
        "order": "created_at",
        "columns": ("signature", "wallet", "mint", "event_at", "wallet_score",
                    "wallet_win_rate", "market_liquidity_usd", "market_volume_h1_usd",
                    "status", "created_at"),
        "conflict": "signature",
    },
}


def _archive_enabled() -> bool:
    return bool(os.getenv("NEON_DATABASE_URL", "").strip())


def _clean_interval(value: Any) -> int:
    try:
        return max(60, min(3600, int(value)))
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL


def _insert_sql(target: str, columns: tuple[str, ...], conflict: str) -> str:
    names = ", ".join(columns)
    binds = ", ".join(f"${i}" for i in range(1, len(columns) + 1))
    updates = ", ".join(
        f"{name}=EXCLUDED.{name}" for name in columns
        if name not in conflict.split(", ") and name not in {"captured_at"}
    )
    if target == "sniper_discovery_snapshots":
        names += ", captured_at"
        binds += ", now()"
        updates += ", captured_at=now()"
    return (
        f"INSERT INTO analytics.{target} ({names}) VALUES ({binds}) "
        f"ON CONFLICT ({conflict}) DO UPDATE SET {updates}"
    )


async def archive_once(supabase_request: Callable[..., Awaitable[Any]], pool) -> dict[str, int]:
    """Read bounded public analytics tables and upsert them to Neon."""
    totals: dict[str, int] = {}
    for source, spec in TABLES.items():
        columns = spec["columns"]
        try:
            rows = await supabase_request(
                "GET", source,
                params={
                    "select": ",".join(columns),
                    "order": f'{spec["order"]}.desc',
                    "limit": str(BATCH_SIZE),
                },
            )
            if not isinstance(rows, list) or not rows:
                totals[source] = 0
                continue
            sql = _insert_sql(spec["target"], columns, spec["conflict"])
            async with pool.acquire() as conn:
                async with conn.transaction():
                    for row in rows:
                        if not isinstance(row, dict):
                            continue
                        values = [row.get(column) for column in columns]
                        await conn.execute(sql, *values)
            totals[source] = len(rows)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            totals[source] = -1
            log.warning("[Sniper] Neon archive source=%s failed (%s)", source, type(exc).__name__)
    return totals


async def neon_analytics_archive_worker(supabase_request, feed_state: dict) -> None:
    """Optional archive loop; errors never propagate into trading workers."""
    if not _archive_enabled():
        feed_state["neonArchiveStatus"] = "disabled_no_connection"
        return
    try:
        import asyncpg
    except Exception as exc:
        feed_state["neonArchiveStatus"] = "dependency_missing"
        log.warning("[Sniper] Neon archive disabled: asyncpg unavailable (%s)", type(exc).__name__)
        return

    pool = None
    try:
        pool = await asyncpg.create_pool(
            dsn=os.environ["NEON_DATABASE_URL"],
            min_size=1,
            max_size=2,
            command_timeout=12,
            server_settings={"application_name": "zombcash-sniper-analytics-archive"},
        )
        feed_state["neonArchiveStatus"] = "connected"
        interval = _clean_interval(os.getenv("NEON_ARCHIVE_INTERVAL_SECONDS", DEFAULT_INTERVAL))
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
