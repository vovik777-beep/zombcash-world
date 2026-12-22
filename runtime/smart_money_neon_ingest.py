"""Non-blocking Neon ingestion for Smart Money trade observations.

The existing Sniper persistence path remains authoritative for Live and Paper.
This bounded side-channel feeds only the Neon Smart Money paper copier.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger("zombcash.sniper.smart_money_ingest")

# Hard stop: Neon is retained as a historical store; runtime ingestion is disabled.
NEON_SMART_MONEY_RUNTIME_ENABLED = False
MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
QUEUE_LIMIT = 5000
BATCH_SIZE = 250
FLUSH_SECONDS = 1.0
_pool = None
_queue: asyncio.Queue | None = None
_candidate_queue: asyncio.Queue | None = None
_dropped = 0
_candidate_dropped = 0


def _number(value: Any) -> float | None:
    try:
        result = float(value)
        if result != result or abs(result) == float("inf") or result <= 0:
            return None
        return result
    except (TypeError, ValueError, OverflowError):
        return None


def normalize_observation(event: dict, source: str | None = None) -> dict | None:
    """Map already-normalized feed events to one strict observation shape."""
    if not isinstance(event, dict):
        return None
    mint = str(event.get("mint") or "").strip()
    wallet = str(event.get("trader") or event.get("wallet") or event.get("user") or "").strip()
    signature = str(event.get("signature") or "").strip()
    side = str(event.get("side") or "").strip().lower()
    sol_amount = _number(event.get("solAmount", event.get("sol_amount")))
    token_amount = _number(event.get("tokenAmount", event.get("token_amount")))
    raw_time = event.get("eventAt", event.get("event_at"))
    try:
        if isinstance(raw_time, (int, float)):
            event_at = datetime.fromtimestamp(raw_time / 1000 if raw_time > 10**12 else raw_time, timezone.utc)
        elif raw_time:
            event_at = datetime.fromisoformat(str(raw_time).replace("Z", "+00:00"))
            if event_at.tzinfo is None:
                event_at = event_at.replace(tzinfo=timezone.utc)
        else:
            event_at = datetime.now(timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    if not MINT_RE.fullmatch(mint) or not wallet or not signature or side not in {"buy", "sell"}:
        return None
    if sol_amount is None or token_amount is None:
        return None
    observed_source = str(source or event.get("source") or "unknown")[:48]
    return {
        "signature": signature[:160],
        "mint": mint,
        "wallet": wallet[:64],
        "side": side,
        "sol_amount": sol_amount,
        "token_amount": token_amount,
        "event_at": event_at,
        "source": observed_source,
    }


def enqueue_smart_money_trade(event: dict, source: str | None = None) -> bool:
    """Disabled side-channel; preserve the caller's normal trade pipeline."""
    if not NEON_SMART_MONEY_RUNTIME_ENABLED:
        return False
    global _queue, _dropped
    normalized = normalize_observation(event, source)
    if normalized is None:
        return False
    if _queue is None:
        _queue = asyncio.Queue(maxsize=QUEUE_LIMIT)
    try:
        _queue.put_nowait(normalized)
        return True
    except asyncio.QueueFull:
        _dropped += 1
        if _dropped == 1 or _dropped % 100 == 0:
            log.warning("[SmartMoney Neon] ingestion queue full; dropped=%s", _dropped)
        return False


def _number_or_zero(value: Any) -> float:
    try:
        result = float(value)
        return result if result == result and abs(result) != float("inf") else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def enqueue_smart_money_candidate(row: dict) -> bool:
    """Disabled side-channel; normal Discovery output remains unaffected."""
    if not NEON_SMART_MONEY_RUNTIME_ENABLED:
        return False
    global _candidate_queue, _candidate_dropped
    if not isinstance(row, dict):
        return False
    mint = str(row.get("mint") or "").strip()
    if not MINT_RE.fullmatch(mint):
        return False
    if _candidate_queue is None:
        _candidate_queue = asyncio.Queue(maxsize=1000)
    payload = {
        "mint": mint,
        "liquidity_usd": _number_or_zero(row.get("liquidity_usd")),
        "volume_h1_usd": _number_or_zero(row.get("volume_h1_usd")),
        "buys_m5": int(_number_or_zero(row.get("buys_m5"))),
        "sells_m5": int(_number_or_zero(row.get("sells_m5"))),
        "change_m5_pct": _number_or_zero(row.get("change_m5_pct")),
    }
    try:
        _candidate_queue.put_nowait(payload)
        return True
    except asyncio.QueueFull:
        _candidate_dropped += 1
        if _candidate_dropped == 1 or _candidate_dropped % 100 == 0:
            log.warning("[SmartMoney Neon] candidate queue full; dropped=%s", _candidate_dropped)
        return False


async def _ensure_pool():
    global _pool
    if _pool is not None:
        return _pool
    dsn = (os.getenv("NEON_DATABASE_URL") or "").strip()
    if not dsn:
        return None
    try:
        import asyncpg
        _pool = await asyncpg.create_pool(
            dsn=dsn, min_size=1, max_size=2, command_timeout=10,
            statement_cache_size=0,
            server_settings={"application_name": "zombcash-smart-money-ingestion"},
        )
        return _pool
    except Exception as exc:
        log.warning("[SmartMoney Neon] ingestion connection unavailable (%s)", type(exc).__name__)
        return None


CANDIDATE_UPSERT_SQL = """
INSERT INTO analytics.smart_money_discovery_candidates
    (mint,liquidity_usd,volume_h1_usd,buys_m5,sells_m5,change_m5_pct,updated_at)
VALUES ($1,$2,$3,$4,$5,$6,now())
ON CONFLICT (mint) DO UPDATE SET
    liquidity_usd=EXCLUDED.liquidity_usd, volume_h1_usd=EXCLUDED.volume_h1_usd,
    buys_m5=EXCLUDED.buys_m5, sells_m5=EXCLUDED.sells_m5,
    change_m5_pct=EXCLUDED.change_m5_pct, updated_at=now()
"""

INSERT_SQL = """
INSERT INTO analytics.smart_money_native_observations
    (signature,mint,wallet,side,sol_amount,token_amount,event_at,source)
VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
ON CONFLICT (signature) DO NOTHING
"""


async def smart_money_neon_ingestion_worker(feed_state: dict) -> None:
    """Neon ingestion is hard-disabled; historical records remain untouched."""
    if not NEON_SMART_MONEY_RUNTIME_ENABLED:
        feed_state["smartMoneyIngestionStatus"] = "disabled_historical_only"
        feed_state["smartMoneyIngestionQueue"] = 0
        feed_state["smartMoneyIngestionCandidateQueue"] = 0
        feed_state["smartMoneyIngestionPendingRetry"] = 0
        return
    global _pool
    if os.getenv("SMART_MONEY_SHADOW_ENABLED", "true").strip().lower() in {"0", "false", "off", "no"}:
        feed_state["smartMoneyIngestionStatus"] = "disabled_by_config"
        return
    if os.getenv("SMART_MONEY_SHADOW_MODE", "paper").strip().lower() != "paper":
        feed_state["smartMoneyIngestionStatus"] = "blocked_non_paper_mode"
        return
    if _queue is None:
        globals()["_queue"] = asyncio.Queue(maxsize=QUEUE_LIMIT)
    if _candidate_queue is None:
        globals()["_candidate_queue"] = asyncio.Queue(maxsize=1000)
    queue = _queue
    candidate_queue = _candidate_queue
    last_refresh = 0.0
    pending_batch: list[dict] = []
    pending_candidate_batch: list[dict] = []
    while True:
        try:
            pool = await _ensure_pool()
            if pool is None:
                feed_state["smartMoneyIngestionStatus"] = "waiting_for_neon"
                await asyncio.sleep(15)
                continue

            # Do not dequeue a newer batch until the previous one is committed.
            if not pending_batch:
                try:
                    pending_batch.append(await asyncio.wait_for(queue.get(), timeout=FLUSH_SECONDS))
                except asyncio.TimeoutError:
                    pass
                while len(pending_batch) < BATCH_SIZE:
                    try:
                        pending_batch.append(queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break
            if pending_batch:
                async with pool.acquire() as conn:
                    async with conn.transaction():
                        await conn.executemany(INSERT_SQL, [
                            (x["signature"], x["mint"], x["wallet"], x["side"],
                             x["sol_amount"], x["token_amount"], x["event_at"], x["source"])
                            for x in pending_batch
                        ])
                committed = len(pending_batch)
                for _ in pending_batch:
                    queue.task_done()
                feed_state["smartMoneyIngestionPersisted"] = int(feed_state.get("smartMoneyIngestionPersisted", 0)) + committed
                feed_state["smartMoneyIngestionLastAt"] = int(time.time() * 1000)
                pending_batch.clear()

            if not pending_candidate_batch:
                while len(pending_candidate_batch) < 100:
                    try:
                        pending_candidate_batch.append(candidate_queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break
            if pending_candidate_batch:
                async with pool.acquire() as conn:
                    await conn.executemany(CANDIDATE_UPSERT_SQL, [
                        (x["mint"], x["liquidity_usd"], x["volume_h1_usd"],
                         x["buys_m5"], x["sells_m5"], x["change_m5_pct"])
                        for x in pending_candidate_batch
                    ])
                for _ in pending_candidate_batch:
                    candidate_queue.task_done()
                pending_candidate_batch.clear()

            if time.monotonic() - last_refresh >= 60:
                async with pool.acquire() as conn:
                    result = await conn.fetchrow("SELECT * FROM analytics.refresh_smart_money_scores()")
                feed_state["smartMoneyIngestionLastRefresh"] = dict(result) if result else {}
                last_refresh = time.monotonic()
            feed_state["smartMoneyIngestionQueue"] = queue.qsize() + len(pending_batch)
            feed_state["smartMoneyIngestionCandidateQueue"] = candidate_queue.qsize() + len(pending_candidate_batch)
            feed_state["smartMoneyIngestionPendingRetry"] = len(pending_batch) + len(pending_candidate_batch)
            feed_state["smartMoneyIngestionTradeDrops"] = _dropped
            feed_state["smartMoneyIngestionCandidateDrops"] = _candidate_dropped
            feed_state["smartMoneyIngestionStatus"] = "ok"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Keep dequeued rows in pending_* and retry them before taking newer work.
            feed_state["smartMoneyIngestionStatus"] = "partial_error_retrying"
            feed_state["smartMoneyIngestionPendingRetry"] = len(pending_batch) + len(pending_candidate_batch)
            feed_state["smartMoneyIngestionTradeDrops"] = _dropped
            feed_state["smartMoneyIngestionCandidateDrops"] = _candidate_dropped
            log.warning(
                "[SmartMoney Neon] ingestion batch failed; retaining trades=%s candidates=%s (%s)",
                len(pending_batch), len(pending_candidate_batch), type(exc).__name__,
            )
            await asyncio.sleep(3)
