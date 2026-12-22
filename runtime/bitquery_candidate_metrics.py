"""Read-only Bitquery metrics for a small, bounded set of Live candidates.

This worker is observational only: it never gates, reorders, submits, or persists trades.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any

import aiohttp

log = logging.getLogger("zombcash.sniper.bitquery")

BITQUERY_URL = "https://streaming.bitquery.io/graphql"
CACHE_TTL_SECONDS = 60.0
REFRESH_INTERVAL_SECONDS = 60.0
REQUEST_TIMEOUT_SECONDS = 12.0
MAX_CANDIDATES_PER_CYCLE = 5
MAX_ROWS = 1000

QUERY = """
query CandidateMetrics($tokenId: String!) {
  Trading {
    Trades(
      limit: {count: 1000}
      orderBy: [{descending: Block_Time}, {ascending: TradeIndex}]
      where: {
        Block: {Time: {since_relative: {hours_ago: 1}}}
        Pair: {
          Market: {Network: {is: "Solana"}}
          Token: {Id: {is: $tokenId}}
        }
      }
    ) {
      TradeIndex
      Side
      AmountsInUsd { Quote }
      TransactionHeader { Hash Fee }
      Block { Time }
    }
  }
}
"""

_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def _as_float(value: Any) -> float | None:
    try:
        number = float(value)
        if number < 0 or number != number or number in (float("inf"), float("-inf")):
            return None
        return number
    except (TypeError, ValueError, OverflowError):
        return None


async def fetch_candidate_metrics(
    session: aiohttp.ClientSession,
    mint: str,
    *,
    token: str | None = None,
) -> dict[str, Any]:
    """Fetch one mint's rolling-hour volume and unique-transaction fees."""
    now = time.monotonic()
    cached = _cache.get(mint)
    if cached and now - cached[0] < CACHE_TTL_SECONDS:
        return dict(cached[1])

    api_token = token or os.getenv("BITQUERY_TOKEN")
    if not api_token:
        return {"status": "disabled_missing_token"}

    variables = {"tokenId": f"bid:solana:{mint}"}
    try:
        async with session.post(
            BITQUERY_URL,
            json={"query": QUERY, "variables": variables},
            headers={
                "Authorization": f"Bearer {api_token}",
                "Content-Type": "application/json",
            },
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
        ) as response:
            if response.status != 200:
                return {"status": "http_error", "http_status": response.status}
            payload = await response.json()
    except asyncio.CancelledError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return {"status": "request_error"}

    if not isinstance(payload, dict) or payload.get("errors"):
        return {"status": "graphql_error"}

    rows = (
        payload.get("data", {})
        .get("Trading", {})
        .get("Trades", [])
    )
    if not isinstance(rows, list):
        return {"status": "invalid_response"}

    # TradeIndex identifies the swap leg within a transaction. It also removes
    # exact duplicate rows returned by the Trading API.
    unique_swaps: dict[tuple[str, str], dict[str, Any]] = {}
    unique_fees: dict[str, int] = {}
    for row in rows:
        header = row.get("TransactionHeader") or {}
        signature = header.get("Hash")
        trade_index = row.get("TradeIndex")
        if not signature:
            continue
        if trade_index is not None:
            unique_swaps[(str(signature), str(trade_index))] = row
        fee = header.get("Fee")
        if fee is not None:
            try:
                fee_value = int(fee)
                if fee_value >= 0:
                    unique_fees[str(signature)] = fee_value
            except (TypeError, ValueError, OverflowError):
                pass

    buy_volume = 0.0
    sell_volume = 0.0
    for row in unique_swaps.values():
        amount = _as_float((row.get("AmountsInUsd") or {}).get("Quote"))
        if amount is None:
            continue
        side = str(row.get("Side") or "").lower()
        if side == "buy":
            buy_volume += amount
        elif side == "sell":
            sell_volume += amount

    # A full page may be truncated by the API limit; never label it complete.
    partial = len(rows) >= MAX_ROWS
    result = {
        "status": "partial" if partial else "ok",
        "volume_1h_usd": round(buy_volume + sell_volume, 2),
        "buy_volume_1h_usd": round(buy_volume, 2),
        "sell_volume_1h_usd": round(sell_volume, 2),
        "network_fees_1h_sol": round(sum(unique_fees.values()) / 1_000_000_000, 9),
        "trades_1h": len(unique_swaps),
        "transactions_1h": len(unique_fees),
        "partial": partial,
        "source": "bitquery",
        "window_seconds": 3600,
        "updated_at": int(time.time()),
    }
    if not partial:
        _cache[mint] = (time.monotonic(), result)
    return result


async def bitquery_candidate_metrics_worker(state: dict[str, Any]) -> None:
    """Refresh metrics for at most five current Live candidates per minute."""
    state["bitqueryMetricsStatus"] = "starting"
    try:
        while True:
            mints = state.get("bitqueryCandidateMints") or []
            selected = list(dict.fromkeys(
                mint for mint in mints
                if isinstance(mint, str) and 32 <= len(mint) <= 44
            ))[:MAX_CANDIDATES_PER_CYCLE]

            if not os.getenv("BITQUERY_TOKEN"):
                state["bitqueryMetricsStatus"] = "disabled_missing_token"
            elif not selected:
                state["bitqueryMetricsStatus"] = "waiting_for_candidates"
            else:
                metrics = state.setdefault("bitqueryCandidateMetrics", {})
                state["bitqueryMetricsStatus"] = "refreshing"
                async with aiohttp.ClientSession() as session:
                    # Sequential requests deliberately cap external concurrency at one.
                    for mint in selected:
                        result = await fetch_candidate_metrics(session, mint)
                        metrics[mint] = result
                        if result.get("status") in {"http_error", "request_error", "graphql_error"}:
                            log.warning("[Sniper] Bitquery metrics unavailable mint=%s status=%s", mint, result.get("status"))
                state["bitqueryMetricsUpdatedAt"] = int(time.time())
                state["bitqueryMetricsStatus"] = "active"
                state["bitqueryMetricsCandidateCount"] = len(selected)
            await asyncio.sleep(REFRESH_INTERVAL_SECONDS)
    except asyncio.CancelledError:
        state["bitqueryMetricsStatus"] = "stopped"
        raise
