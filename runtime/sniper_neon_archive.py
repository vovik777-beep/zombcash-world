"""Best-effort, resumable Supabase -> Neon archive for Sniper analytics.

Reads only public analytics tables from Supabase. Neon is an optional analytical
sink and is never awaited by live BUY/SELL workers.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

log = logging.getLogger("zombcash.sniper.neon_archive")
BATCH_SIZE = 250
DEFAULT_INTERVAL = 300
DEFAULT_RECONCILE_DAYS = 30

# Each mapping item is (Supabase source column, Neon destination column).
TABLES = {
    "sniper_discovery_candidates": {
        "target": "sniper_discovery_snapshots",
        "mapping": tuple((name, name) for name in (
            "mint", "token_name", "token_symbol", "pair_address", "dex_id", "quote_mint",
            "price_usd", "liquidity_usd", "volume_m5_usd", "volume_h1_usd",
            "buys_m5", "sells_m5", "change_m5_pct", "market_cap_usd", "source_keys",
            "source_details", "source_mentions", "independent_buyers_5m",
            "independent_buyers_15m", "buy_sol_5m", "sell_sol_5m",
            "max_buyer_share_5m", "shadow_eligible", "shadow_score", "status",
            "first_seen_at", "last_seen_at", "last_trade_at",
        )) + (("updated_at", "source_updated_at"),),
        "key": "mint", "source_time": "updated_at", "target_time": "source_updated_at",
        "snapshot": True,
    },
    "sniper_smart_money_trade_observations": {
        "target": "smart_money_trade_observations",
        "mapping": tuple((name, name) for name in (
            "signature", "mint", "trader", "side", "sol_amount", "token_amount",
            "event_at", "received_at", "source",
        )),
        "key": "signature", "source_time": "received_at", "target_time": "received_at",
        "conflict": "signature",
    },
    "sniper_smart_money_wallet_scores": {
        "target": "smart_money_wallet_scores",
        "mapping": tuple((name, name) for name in (
            "wallet", "closed_mints", "winning_mints", "losing_mints",
            "estimated_realized_pnl_sol", "win_rate", "score", "qualified", "last_trade_at",
        )) + (("updated_at", "source_updated_at"),),
        "key": "wallet", "source_time": "updated_at", "target_time": "source_updated_at",
        "conflict": "wallet",
    },
    "sniper_smart_money_copy_signals": {
        "target": "smart_money_copy_signals",
        "mapping": tuple((name, name) for name in (
            "signature", "wallet", "mint", "event_at", "wallet_score", "wallet_win_rate",
            "market_liquidity_usd", "market_volume_h1_usd", "status",
        )) + (("created_at", "source_created_at"),),
        "key": "signature", "source_time": "created_at", "target_time": "source_created_at",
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


def _insert_sql(spec: dict) -> str:
    mapping = spec["mapping"]
    columns = [target for _, target in mapping]
    binds = [f"${i}" for i in range(1, len(mapping) + 1)]
    if spec.get("snapshot"):
        columns.append("captured_at")
        binds.append("now()")
        return (
            f"INSERT INTO analytics.{spec['target']} ({', '.join(columns)}) "
            f"VALUES ({', '.join(binds)}) ON CONFLICT (mint, source_updated_at) DO NOTHING"
        )
    conflict = spec["conflict"]
    updates = [f"{column}=EXCLUDED.{column}" for column in columns if column != conflict]
    return (
        f"INSERT INTO analytics.{spec['target']} ({', '.join(columns)}) "
        f"VALUES ({', '.join(binds)}) ON CONFLICT ({conflict}) "
        f"DO UPDATE SET {', '.join(updates)}"
    )


_TIMESTAMP_COLUMNS = {
    "updated_at", "event_at", "received_at", "created_at",
    "first_seen_at", "last_seen_at", "last_trade_at",
}


def _adapt_value(column: str, value: Any) -> Any:
    """Convert PostgREST JSON values to asyncpg-native parameter types."""
    if value is None:
        return None
    if column in _TIMESTAMP_COLUMNS and isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    if column == "source_details" and isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    return value


async def archive_once(supabase_request: Callable[..., Awaitable[Any]], pool) -> dict[str, int]:
    """Archive one bounded page per source, persisting its keyset cursor atomically."""
    totals: dict[str, int] = {}
    for source, spec in TABLES.items():
        source_columns = [source_column for source_column, _ in spec["mapping"]]
        try:
            async with pool.acquire() as conn:
                progress = await conn.fetchrow(
                    "SELECT cursor_ts, cursor_key, backfill_complete, "
                    "reconcile_cursor_ts, reconcile_cursor_key, reconcile_started_at "
                    "FROM analytics.archive_progress WHERE source_table=$1", source
                )
            params = {
                "select": ",".join(source_columns),
                "order": f"{spec['source_time']}.asc,{spec['key']}.asc",
                "limit": str(BATCH_SIZE),
            }
            reconciling = bool(progress and progress["backfill_complete"])
            if reconciling:
                started_at = progress["reconcile_started_at"]
                if started_at is None:
                    days = max(1, min(90, int(os.getenv("NEON_ARCHIVE_RECONCILE_DAYS", DEFAULT_RECONCILE_DAYS))))
                    started_at = datetime.now(timezone.utc) - __import__("datetime").timedelta(days=days)
                params[spec["source_time"]] = f"gte.{started_at.isoformat()}"
                cursor_ts = progress["reconcile_cursor_ts"]
                cursor_key = progress["reconcile_cursor_key"]
            else:
                cursor_ts = progress["cursor_ts"] if progress else None
                cursor_key = progress["cursor_key"] if progress else None
            if cursor_ts is not None:
                stamp = cursor_ts.isoformat()
                key = str(cursor_key)
                params["or"] = (
                    f'({spec["source_time"]}.gt.{stamp},'
                    f'and({spec["source_time"]}.eq.{stamp},{spec["key"]}.gt.{key}))'
                )
            rows = await supabase_request("GET", source, params=params)
            if not isinstance(rows, list):
                raise TypeError("Supabase archive response was not a row list")
            if not rows:
                async with pool.acquire() as conn:
                    if reconciling:
                        await conn.execute(
                            "UPDATE analytics.archive_progress SET reconcile_cursor_ts=NULL, "
                            "reconcile_cursor_key=NULL, reconcile_started_at=NULL, updated_at=now() "
                            "WHERE source_table=$1", source
                        )
                    else:
                        await conn.execute(
                            "INSERT INTO analytics.archive_progress "
                            "(source_table, backfill_complete, updated_at) VALUES ($1, TRUE, now()) "
                            "ON CONFLICT (source_table) DO UPDATE SET "
                            "backfill_complete=TRUE, updated_at=now()", source
                        )
                totals[source] = 0
                continue

            # Validate the page before opening the destination transaction. Never
            # advance past a malformed row or silently skip part of a page.
            prepared = []
            last_cursor = None
            for row in rows:
                if not isinstance(row, dict) or not row.get(spec["source_time"]) or not row.get(spec["key"]):
                    raise ValueError(f"Malformed source row in {source}")
                stamp_value = _adapt_value(spec["source_time"], row[spec["source_time"]])
                key_value = str(row[spec["key"]])
                prepared.append(tuple(_adapt_value(name, row.get(name)) for name in source_columns))
                last_cursor = (stamp_value, key_value)

            sql = _insert_sql(spec)
            async with pool.acquire() as conn:
                async with conn.transaction():
                    for values in prepared:
                        await conn.execute(sql, *values)
                    if reconciling:
                        await conn.execute(
                            "UPDATE analytics.archive_progress SET reconcile_cursor_ts=$2, "
                            "reconcile_cursor_key=$3, reconcile_started_at=COALESCE(reconcile_started_at,$4), "
                            "rows_archived=rows_archived+$5, updated_at=now() WHERE source_table=$1",
                            source, last_cursor[0], last_cursor[1],
                            progress["reconcile_started_at"] or datetime.now(timezone.utc),
                            len(prepared),
                        )
                    else:
                        await conn.execute(
                            "INSERT INTO analytics.archive_progress "
                            "(source_table, cursor_ts, cursor_key, backfill_complete, rows_archived, updated_at) "
                            "VALUES ($1, $2, $3, FALSE, $4, now()) "
                            "ON CONFLICT (source_table) DO UPDATE SET "
                            "cursor_ts=EXCLUDED.cursor_ts, cursor_key=EXCLUDED.cursor_key, "
                            "backfill_complete=FALSE, rows_archived=analytics.archive_progress.rows_archived "
                            "+ EXCLUDED.rows_archived, updated_at=now()",
                            source, last_cursor[0], last_cursor[1], len(prepared),
                        )
            totals[source] = len(prepared)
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
