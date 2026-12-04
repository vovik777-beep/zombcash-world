"""Live entry and exit orchestration. Both loops fail closed behind readiness and global gates."""
from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from aiohttp import ClientSession, ClientTimeout

from sniper_execution import live_execution_enabled, live_execution_ready
from sniper_live_lifecycle import submit_live_order

log = logging.getLogger("zombcash.sniper.live_engine")

LIVE_ENTRY_DATABASE_CHECKS = (
    "fill_ledger", "wallet_bound_orders", "cost_basis", "movement_tracking",
    "order_prepare", "order_transition", "order_wallet_secret", "fill_accounting",
    "price_marking", "fill_reconciliation", "unknown_order_reconciliation",
    "entry_candidates", "exit_monitoring", "exit_retry", "exit_attempt_recording",
    "entry_buy_count_filter", "entry_social_filter",
)
LIVE_EXIT_DATABASE_CHECKS = (
    "fill_ledger", "wallet_bound_orders", "cost_basis", "movement_tracking",
    "order_prepare", "order_transition", "order_wallet_secret", "fill_accounting",
    "price_marking", "fill_reconciliation", "unknown_order_reconciliation",
    "exit_monitoring", "exit_retry", "exit_attempt_recording", "trailing_exit_tracking",
)


async def _live_database_missing_checks(supabase_request, required_checks):
    """Fail closed unless the deployed database supports the required Live lifecycle."""
    try:
        health = await supabase_request("POST", "rpc/sniper_live_engine_health", payload={})
    except Exception as exc:
        log.warning("[Sniper] Live database readiness lookup failed (%s)", type(exc).__name__)
        return list(required_checks)
    checks = health.get("checks") if isinstance(health, dict) and isinstance(health.get("checks"), dict) else {}
    return [name for name in required_checks if checks.get(name) is not True]


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


LIVE_ENTRY_MIN_LIQUIDITY_USD = 5000.0
LIVE_ENTRY_LIQUIDITY_TIMEOUT_SECONDS = 10


def candidate_liquidity_is_safe(liquidity_usd: float | None) -> bool:
    """Fail closed unless a fresh external market quote confirms adequate liquidity."""
    try:
        value = float(liquidity_usd)
    except (TypeError, ValueError):
        return False
    return math.isfinite(value) and value >= LIVE_ENTRY_MIN_LIQUIDITY_USD


async def _fetch_live_candidate_liquidity(mints: list[str]) -> dict[str, float]:
    """Fetch current SOL/stablecoin pool liquidity; never infer it from virtual reserves."""
    from sniper_paper_price_feed import (
        _fetch_jupiter_prices_batched,
        _fetch_token_pairs_batch,
        normalize_jupiter_paper_mark,
    )

    unique = list(dict.fromkeys(str(mint) for mint in mints if mint))
    if not unique:
        return {}

    liquidity_by_mint: dict[str, float] = {}
    timeout = ClientTimeout(total=LIVE_ENTRY_LIQUIDITY_TIMEOUT_SECONDS, connect=4)
    async with ClientSession(timeout=timeout) as session:
        pairs_by_mint = await _fetch_token_pairs_batch(session, unique)
        quote_symbols = {"SOL", "WSOL", "USDC", "USDT"}
        for mint in unique:
            candidates = []
            for pair in pairs_by_mint.get(mint, []):
                if not isinstance(pair, dict) or pair.get("chainId") != "solana":
                    continue
                base = pair.get("baseToken") if isinstance(pair.get("baseToken"), dict) else {}
                quote = pair.get("quoteToken") if isinstance(pair.get("quoteToken"), dict) else {}
                base_address = str(base.get("address") or "")
                quote_address = str(quote.get("address") or "")
                base_symbol = str(base.get("symbol") or "").upper()
                quote_symbol = str(quote.get("symbol") or "").upper()
                is_supported_quote = (
                    base_address == mint and quote_symbol in quote_symbols
                ) or (
                    quote_address == mint and base_symbol in quote_symbols
                )
                liquidity = _number((pair.get("liquidity") or {}).get("usd"))
                if is_supported_quote and liquidity is not None and liquidity > 0:
                    candidates.append(liquidity)
            if candidates:
                liquidity_by_mint[mint] = max(candidates)

        # Jupiter is a fallback only when DexScreener has no matching SOL/stable pool.
        missing = [mint for mint in unique if mint not in liquidity_by_mint]
        if missing:
            prices = await _fetch_jupiter_prices_batched(session, missing)
            observed_at_ms = int(time.time() * 1000)
            for mint in missing:
                mark = normalize_jupiter_paper_mark(prices, mint, observed_at_ms)
                if mark:
                    try:
                        liquidity_by_mint[mint] = float(mark.get("liquidityUsd") or 0)
                    except (TypeError, ValueError):
                        continue
    return liquidity_by_mint


def _number(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


async def process_live_entry_candidates(
    supabase_request: Callable[..., Awaitable[Any]],
    *,
    submit_order: Callable[..., Awaitable[dict]] = submit_live_order,
    limit: int = 20,
) -> dict:
    rows = await supabase_request("POST", "rpc/sniper_live_entry_candidates", payload={})
    if not isinstance(rows, list):
        return {"checked": 0, "submitted": 0, "confirmed": 0, "unknown": 0, "failed": 0, "errors": 1}
    checked = submitted = confirmed = unknown = failed = errors = liquidity_rejected = 0
    candidates = [row for row in rows[:max(1, min(int(limit), 50))] if isinstance(row, dict)]
    candidate_mints = [str(row.get("mint") or "") for row in candidates if row.get("mint")]
    try:
        liquidity_by_mint = await _fetch_live_candidate_liquidity(candidate_mints)
    except Exception as exc:
        # Fail closed: no fresh independent liquidity result means no Live entry.
        log.warning("[Sniper] Live candidate liquidity lookup failed (%s); entries skipped", type(exc).__name__)
        return {
            "checked": len(candidates), "submitted": 0, "confirmed": 0,
            "unknown": 0, "failed": 0, "errors": 1,
            "liquidity_rejected": len(candidates),
        }
    for row in candidates:
        if not isinstance(row, dict):
            continue
        checked += 1
        try:
            telegram_id = int(row.get("telegram_id"))
            mint = str(row.get("mint") or "")
            launch_at = str(row.get("launch_at") or "")
            amount = float(row.get("max_trade_sol"))
            if telegram_id <= 0 or not mint or not launch_at or amount <= 0:
                errors += 1
                continue
            if not candidate_liquidity_is_safe(liquidity_by_mint.get(mint)):
                liquidity_rejected += 1
                continue
            client_order_id = str(uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"zombcash-live-entry:{telegram_id}:{mint}:{launch_at}",
            ))
            result = await submit_order(
                telegram_id=telegram_id,
                client_order_id=client_order_id,
                mint=mint,
                side="buy",
                amount=amount,
                supabase_request=supabase_request,
            )
            status = str(result.get("status") or "unknown") if isinstance(result, dict) else "unknown"
            if status in {"prepared", "broadcasting", "submitted"}:
                submitted += 1
            elif status == "confirmed":
                confirmed += 1
            elif status == "failed":
                failed += 1
            else:
                unknown += 1
        except Exception as exc:
            errors += 1
            log.warning("Live entry candidate failed (%s)", type(exc).__name__)
    return {
        "checked": checked, "submitted": submitted, "confirmed": confirmed,
        "unknown": unknown, "failed": failed, "errors": errors,
        "liquidity_rejected": liquidity_rejected,
    }


async def manual_close_live_position(
    supabase_request: Callable[..., Awaitable[Any]],
    *,
    telegram_id: int,
    position_id: str,
    submit_order: Callable[..., Awaitable[dict]] = submit_live_order,
) -> dict:
    """Close the full remaining quantity of one authenticated user's Live position.

    The position is resolved server-side by its UUID and owner. The existing
    order-prepare RPC serializes sells and rejects duplicate/pending exits.
    """
    if not isinstance(telegram_id, int) or isinstance(telegram_id, bool) or telegram_id <= 0:
        raise ValueError("invalid_telegram_id")
    try:
        normalized_position_id = str(uuid.UUID(str(position_id)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("invalid_live_position_id") from exc

    rows = await supabase_request("POST", "rpc/sniper_live_open_positions", payload={})
    if not isinstance(rows, list):
        raise RuntimeError("live_positions_unavailable")
    position = next((
        row for row in rows
        if isinstance(row, dict)
        and str(row.get("position_id") or "") == normalized_position_id
        and int(row.get("telegram_id") or 0) == telegram_id
    ), None)
    if position is None:
        raise LookupError("live_position_not_found")

    mint = str(position.get("mint") or "")
    try:
        quantity = float(position.get("quantity") or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid_live_position_quantity") from exc
    if not mint or not math.isfinite(quantity) or quantity <= 0:
        raise ValueError("invalid_live_position_quantity")

    previous_exit = str(position.get("last_exit_order_id") or "")
    if previous_exit:
        retry_allowed = await supabase_request(
            "POST",
            "rpc/sniper_live_exit_retry_allowed",
            payload={"p_order_id": previous_exit, "p_cooldown_seconds": 30},
        )
        if retry_allowed is not True:
            raise RuntimeError("live_exit_pending_chain_reconciliation")

    result = await submit_order(
        telegram_id=telegram_id,
        client_order_id=str(uuid.uuid4()),
        mint=mint,
        side="sell",
        amount=quantity,
        supabase_request=supabase_request,
    )
    if isinstance(result, dict) and result.get("status") == "failed" and result.get("orderId"):
        await supabase_request(
            "POST",
            "rpc/sniper_live_position_note_exit_attempt",
            payload={
                "p_position_id": normalized_position_id,
                "p_order_id": str(result["orderId"]),
            },
        )
    return result if isinstance(result, dict) else {"status": "unknown", "errorCode": "invalid_execution_result"}


async def process_live_exit_positions(
    supabase_request: Callable[..., Awaitable[Any]],
    *,
    submit_order: Callable[..., Awaitable[dict]] = submit_live_order,
    now: datetime | None = None,
    limit: int = 50,
) -> dict:
    rows = await supabase_request("POST", "rpc/sniper_live_open_positions", payload={})
    flash_dump_rows = await supabase_request("POST", "rpc/sniper_live_flash_dump_mints", payload={})
    flash_dump_mints = {
        str(item.get("mint")) for item in flash_dump_rows
        if isinstance(item, dict) and item.get("mint")
    } if isinstance(flash_dump_rows, list) else set()
    if not isinstance(rows, list):
        return {"checked": 0, "triggered": 0, "stale": 0, "errors": 1}
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    checked = triggered = stale = errors = blocked_pending = 0
    for row in rows[:max(1, min(int(limit), 100))]:
        if not isinstance(row, dict):
            continue
        checked += 1
        try:
            last_mark_at = _parse_datetime(row.get("last_mark_at"))
            if last_mark_at is None or (current - last_mark_at).total_seconds() > 90:
                stale += 1
                continue
            quantity = float(row.get("quantity") or 0)
            net_pct = float(row.get("net_pnl_pct"))
            take_profit = float(row.get("take_profit_pct") or 0)
            stop_loss = float(row.get("stop_loss_pct") or 0)
            peak_net_pct = max(float(row.get("peak_net_pnl_pct") or 0), net_pct)
            trailing_distance = float(row.get("trailing_distance_pct") or 0)
            trailing_activated = take_profit > 0 and peak_net_pct >= take_profit
            if quantity <= 0:
                continue

            reason = None
            if str(row.get("mint") or "") in flash_dump_mints:
                reason = "flash_dump"
            elif stop_loss > 0 and net_pct <= -stop_loss:
                reason = "stop"
            elif trailing_activated and trailing_distance > 0 and net_pct <= peak_net_pct - trailing_distance:
                reason = "trailing_stop"
            elif not trailing_activated:
                idle_seconds = int(row.get("idle_exit_seconds") or 0)
                last_movement_at = _parse_datetime(row.get("last_movement_at")) or _parse_datetime(row.get("opened_at"))
                if idle_seconds > 0 and last_movement_at and current >= last_movement_at + timedelta(seconds=idle_seconds):
                    reason = "stagnant"
            if reason is None:
                continue

            telegram_id = int(row.get("telegram_id"))
            position_id = str(row.get("position_id") or "")
            mint = str(row.get("mint") or "")
            if telegram_id <= 0 or not position_id or not mint:
                errors += 1
                continue
            previous_exit = str(row.get("last_exit_order_id") or "none")
            if previous_exit != "none":
                retry_allowed = await supabase_request(
                    "POST",
                    "rpc/sniper_live_exit_retry_allowed",
                    payload={"p_order_id": previous_exit, "p_cooldown_seconds": 30},
                )
                if retry_allowed is not True:
                    blocked_pending += 1
                    log.warning(
                        "[Sniper] Live exit blocked: unresolved previous order position=%s "
                        "reason=%s previous_order=%s; waiting for definitive chain reconciliation",
                        position_id, reason, previous_exit,
                    )
                    continue

            client_order_id = str(uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"zombcash-live-exit:{position_id}:{reason}:{previous_exit}",
            ))
            result = await submit_order(
                telegram_id=telegram_id,
                client_order_id=client_order_id,
                mint=mint,
                side="sell",
                amount=quantity,
                supabase_request=supabase_request,
            )
            if isinstance(result, dict) and result.get("status") == "failed" and result.get("orderId"):
                await supabase_request(
                    "POST",
                    "rpc/sniper_live_position_note_exit_attempt",
                    payload={"p_position_id": position_id, "p_order_id": str(result["orderId"])},
                )
            triggered += 1
        except Exception as exc:
            errors += 1
            log.warning("Live exit position check failed (%s)", type(exc).__name__)
    return {
        "checked": checked, "triggered": triggered, "stale": stale,
        "blocked_pending": blocked_pending, "errors": errors,
    }


async def live_entry_worker(supabase_request, state) -> None:
    while True:
        try:
            if not live_execution_ready() or not live_execution_enabled():
                state["liveEntryStatus"] = "locked"
            else:
                missing = await _live_database_missing_checks(supabase_request, LIVE_ENTRY_DATABASE_CHECKS)
                state["liveEntryMissingDatabaseChecks"] = missing
                if missing:
                    state["liveEntryStatus"] = "locked_database_migrations"
                else:
                    result = await process_live_entry_candidates(supabase_request)
                    state["liveEntryStatus"] = "active"
                    state["liveEntryLastAt"] = int(time.time() * 1000)
                    state["liveEntryLastSweep"] = result
                    if result["checked"]:
                        log.info("[Sniper] Live entry sweep checked=%s confirmed=%s failed=%s errors=%s", result["checked"], result["confirmed"], result["failed"], result["errors"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state["liveEntryStatus"] = "error"
            state["liveEntryLastError"] = type(exc).__name__
            log.warning("[Sniper] Live entry worker failed (%s)", type(exc).__name__)
        await asyncio.sleep(5)


async def live_exit_worker(supabase_request, state) -> None:
    while True:
        try:
            if not live_execution_ready() or not live_execution_enabled():
                state["liveExitStatus"] = "locked"
            else:
                missing = await _live_database_missing_checks(supabase_request, LIVE_EXIT_DATABASE_CHECKS)
                state["liveExitMissingDatabaseChecks"] = missing
                if missing:
                    state["liveExitStatus"] = "locked_database_migrations"
                else:
                    result = await process_live_exit_positions(supabase_request)
                    state["liveExitStatus"] = "active"
                    state["liveExitLastAt"] = int(time.time() * 1000)
                    state["liveExitLastSweep"] = result
                    if result["triggered"] or result.get("blocked_pending"):
                        log.info(
                            "[Sniper] Live exit sweep checked=%s triggered=%s blocked_pending=%s stale=%s errors=%s",
                            result["checked"], result["triggered"], result.get("blocked_pending", 0),
                            result["stale"], result["errors"],
                        )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state["liveExitStatus"] = "error"
            state["liveExitLastError"] = type(exc).__name__
            log.warning("[Sniper] Live exit worker failed (%s)", type(exc).__name__)
        await asyncio.sleep(5)
