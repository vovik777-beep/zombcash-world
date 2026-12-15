"""Live entry and exit orchestration. Both loops fail closed behind readiness and global gates."""
from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from sniper_execution import (
    classify_signature_status, fetch_signature_status,
    live_buy_enabled, live_execution_enabled, live_execution_ready,
)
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



async def process_live_entry_candidates(
    supabase_request: Callable[..., Awaitable[Any]],
    *,
    submit_order: Callable[..., Awaitable[dict]] = submit_live_order,
    limit: int = 20,
) -> dict:
    rows = await supabase_request("POST", "rpc/sniper_live_entry_candidates", payload={})
    if not isinstance(rows, list):
        return {"checked": 0, "submitted": 0, "confirmed": 0, "unknown": 0, "failed": 0, "errors": 1}
    checked = submitted = confirmed = unknown = failed = errors = 0
    candidates = [row for row in rows[:max(1, min(int(limit), 50))] if isinstance(row, dict)]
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
            raise RuntimeError("live_exit_already_pending_or_cooldown")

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
    checked = triggered = stale = errors = 0
    for row in rows[:max(1, min(int(limit), 100))]:
        if not isinstance(row, dict):
            continue
        checked += 1
        try:
            last_mark_at = _parse_datetime(row.get("last_mark_at"))
            mark_is_fresh = (
                last_mark_at is not None
                and 0 <= (current - last_mark_at).total_seconds() <= 90
            )
            if not mark_is_fresh:
                stale += 1

            quantity = float(row.get("quantity") or 0)
            if quantity <= 0:
                continue

            reason = None
            # A flash-dump signal is an explicit exit trigger and does not depend
            # on a current valuation mark.
            if str(row.get("mint") or "") in flash_dump_mints:
                reason = "flash_dump"
            elif mark_is_fresh:
                net_pct = float(row.get("net_pnl_pct"))
                take_profit = float(row.get("take_profit_pct") or 0)
                stop_loss = float(row.get("stop_loss_pct") or 0)
                peak_net_pct = max(float(row.get("peak_net_pnl_pct") or 0), net_pct)
                trailing_distance = float(row.get("trailing_distance_pct") or 0)
                trailing_activated = take_profit > 0 and peak_net_pct >= take_profit
                if stop_loss > 0 and net_pct <= -stop_loss:
                    reason = "stop"
                elif trailing_activated and trailing_distance > 0 and net_pct <= peak_net_pct - trailing_distance:
                    reason = "trailing_stop"
                elif not trailing_activated:
                    idle_seconds = int(row.get("idle_exit_seconds") or 0)
                    last_movement_at = _parse_datetime(row.get("last_movement_at")) or _parse_datetime(row.get("opened_at"))
                    if idle_seconds > 0 and last_movement_at and current >= last_movement_at + timedelta(seconds=idle_seconds):
                        reason = "stagnant"
            else:
                # Missing/stale price must not disable the independent idle-exit
                # timer. SL/TP/trailing checks remain fail-closed without a fresh mark.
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
                # Resolve an old unknown SELL before retrying. Live broadcasts use
                # recent blockhashes (not durable nonces); after blockhash expiry,
                # a null status across all configured read RPCs is definitive enough
                # to release the stale reservation. Inconclusive RPC errors fail closed.
                # Read through the owner-safe RPC; sniper.live_orders is not
                # exposed as a PostgREST public table.
                prior_rows = await supabase_request(
                    "POST", "rpc/sniper_live_unknown_orders", payload={},
                )
                prior = next(
                    (item for item in prior_rows if isinstance(item, dict)
                     and str(item.get("order_id") or "") == previous_exit),
                    None,
                ) if isinstance(prior_rows, list) else None
                if isinstance(prior, dict) and prior.get("side") == "sell":
                    signature = str(prior.get("signature") or "")
                    # Unknown-order RPC intentionally omits timestamps. A
                    # signature first observed as unknown is reconciled by the
                    # dedicated worker; never assume expiry from age here.
                    age_seconds = 0
                    if signature and age_seconds >= 180:
                        chain_status = await fetch_signature_status(signature)
                        classification = classify_signature_status(chain_status)
                        if classification == "confirmed":
                            await supabase_request(
                                "POST", "rpc/sniper_live_order_transition",
                                payload={"p_order_id": previous_exit, "p_status": "confirmed",
                                         "p_signature": signature, "p_error_code": None,
                                         "p_chain_slot": chain_status.get("slot")},
                            )
                            continue
                        if classification == "failed":
                            await supabase_request(
                                "POST", "rpc/sniper_live_order_transition",
                                payload={"p_order_id": previous_exit, "p_status": "failed",
                                         "p_signature": signature, "p_error_code": "chain_transaction_failed",
                                         "p_chain_slot": chain_status.get("slot")},
                            )
                        elif chain_status is None:
                            await supabase_request(
                                "POST", "rpc/sniper_live_order_transition",
                                payload={"p_order_id": previous_exit, "p_status": "failed",
                                         "p_signature": signature,
                                         "p_error_code": "signature_absent_after_blockhash_expiry",
                                         "p_chain_slot": None},
                            )
                        else:
                            continue
                    else:
                        continue
                retry_allowed = await supabase_request(
                    "POST",
                    "rpc/sniper_live_exit_retry_allowed",
                    payload={"p_order_id": previous_exit, "p_cooldown_seconds": 30},
                )
                if retry_allowed is not True:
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
    return {"checked": checked, "triggered": triggered, "stale": stale, "errors": errors}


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
                elif not live_buy_enabled():
                    state["liveEntryStatus"] = "paused_buys_disabled"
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
                    if result["triggered"]:
                        log.info("[Sniper] Live exit sweep checked=%s triggered=%s stale=%s errors=%s", result["checked"], result["triggered"], result["stale"], result["errors"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state["liveExitStatus"] = "error"
            state["liveExitLastError"] = type(exc).__name__
            log.warning("[Sniper] Live exit worker failed (%s)", type(exc).__name__)
        await asyncio.sleep(5)
