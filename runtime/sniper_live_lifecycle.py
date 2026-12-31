"""Fail-closed orchestration for one managed-wallet Live order.

Only the guarded Live entry/exit workers call this module. There is no public
arbitrary-order route; database state, wallet binding, balance and chain checks
are repeated before any broadcast.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import uuid
import time
import json
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from sniper_execution import (
    LiveExecutionDisabled,
    LiveExecutionError,
    execute_pumpportal_local_trade,
    execute_shrine_local_trade,
    simulate_pumpportal_sell,
    simulate_jupiter_sell,
    simulate_shrine_sell,
    fetch_confirmed_transaction,
    fetch_signature_status,
    fetch_wallet_signatures_since_with_status,
    get_wallet_sol_balance_lamports,
    get_wallet_token_balance,
    get_positive_canonical_sell_balance,
    live_buy_enabled,
    classify_signature_status,
    live_execution_enabled,
    _get_pump_curve_state,
    _get_pump_curve_mayhem_status,
    USDC_MINT,
)
from sniper_live_transaction import extract_live_fill
from sniper_signal_capture import PRE_LAUNCH_WINDOW_MS
from sniper_lp_guard import LP_GUARD, LOCKED as LP_LOCKED, UNLOCKED as LP_UNLOCKED, is_pumpfun_mint

log = logging.getLogger("zombcash.sniper.live_lifecycle")


def _first_launch_event_is_fresh(value, *, now=None):
    """Fail closed unless a First Launch event is at most 10s old (future skew <=5s)."""
    try:
        event_at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if event_at.tzinfo is None:
            event_at = event_at.replace(tzinfo=timezone.utc)
        event_at = event_at.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return False
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    return current - timedelta(seconds=10) <= event_at <= current + timedelta(seconds=5)

def _fill_rejection_reason(transaction, *, wallet_public_key, mint, side):
    """Return a precise, non-secret reason when a confirmed transaction has no parsed fill."""
    from decimal import Decimal, InvalidOperation

    if not isinstance(transaction, dict):
        return "transaction_missing_or_invalid"
    meta = transaction.get("meta")
    tx = transaction.get("transaction")
    if not isinstance(meta, dict):
        return "transaction_meta_missing"
    if meta.get("err") is not None:
        return "transaction_chain_error"
    if not isinstance(tx, dict) or not isinstance(tx.get("message"), dict):
        return "transaction_message_missing"
    message = tx["message"]
    keys = message.get("accountKeys") or []
    normalized_keys = [
        item if isinstance(item, str) else item.get("pubkey")
        for item in keys if isinstance(item, (str, dict))
    ]
    loaded = meta.get("loadedAddresses") or {}
    if isinstance(loaded, dict):
        normalized_keys.extend(
            item for group in ("writable", "readonly")
            for item in (loaded.get(group) or []) if isinstance(item, str)
        )
    try:
        wallet_index = normalized_keys.index(wallet_public_key)
    except ValueError:
        return "wallet_not_in_transaction_account_keys"

    pre = meta.get("preTokenBalances") or []
    post = meta.get("postTokenBalances") or []
    if not isinstance(pre, list) or not isinstance(post, list):
        return "token_balance_arrays_invalid"
    matching = [item for item in pre + post if isinstance(item, dict) and item.get("mint") == mint]
    if not matching:
        return "mint_absent_from_transaction_token_balances"
    owned = [item for item in matching if item.get("owner") == wallet_public_key]
    if not owned:
        return "mint_token_balance_owner_missing_or_mismatched"

    def amount(entry):
        ui = entry.get("uiTokenAmount")
        if not isinstance(ui, dict):
            return None
        raw = ui.get("uiAmountString")
        try:
            if raw not in (None, ""):
                value = Decimal(str(raw))
            else:
                value = Decimal(str(ui.get("amount"))) / (Decimal(10) ** int(ui.get("decimals")))
        except (InvalidOperation, TypeError, ValueError, ZeroDivisionError):
            return None
        return value if value.is_finite() and value >= 0 else None

    def total(entries, target_mint):
        selected = [x for x in entries if isinstance(x, dict) and x.get("mint") == target_mint and x.get("owner") == wallet_public_key]
        values = [amount(x) for x in selected]
        if any(x is None for x in values):
            return None, set()
        indexes = {x.get("accountIndex") for x in selected}
        if any(not isinstance(i, int) or isinstance(i, bool) or i < 0 for i in indexes):
            return None, set()
        return sum(values, Decimal(0)), indexes

    pre_token, pre_idx = total(pre, mint)
    post_token, post_idx = total(post, mint)
    if pre_token is None or post_token is None:
        return "token_amount_or_account_index_invalid"
    token_delta = post_token - pre_token
    if side == "buy" and token_delta <= 0:
        return "token_delta_nonpositive_for_buy"
    if side == "sell" and token_delta >= 0:
        return "token_delta_nonnegative_for_sell"

    pre_balances, post_balances = meta.get("preBalances"), meta.get("postBalances")
    fee = meta.get("fee")
    if not isinstance(pre_balances, list) or not isinstance(post_balances, list):
        return "sol_balance_arrays_invalid"
    if wallet_index >= len(pre_balances) or wallet_index >= len(post_balances):
        return "wallet_balance_index_out_of_range"
    if not isinstance(fee, int) or isinstance(fee, bool) or fee < 0:
        return "network_fee_invalid"

    token_lamports = 0
    for index in pre_idx | post_idx:
        if index >= len(pre_balances) or index >= len(post_balances):
            return "token_account_balance_index_out_of_range"
        if not isinstance(pre_balances[index], int) or not isinstance(post_balances[index], int):
            return "token_account_lamports_invalid"
        token_lamports += post_balances[index] - pre_balances[index]

    pre_wsol, pre_wsol_idx = total(pre, "So11111111111111111111111111111111111111112")
    post_wsol, post_wsol_idx = total(post, "So11111111111111111111111111111111111111112")
    if pre_wsol is None or post_wsol is None:
        return "wrapped_sol_amount_or_index_invalid"
    for index in pre_wsol_idx | post_wsol_idx:
        if index >= len(pre_balances) or index >= len(post_balances):
            return "wrapped_sol_account_balance_index_out_of_range"
        token_lamports += post_balances[index] - pre_balances[index]
    wsol_delta_lamports = int((post_wsol - pre_wsol) * Decimal("1000000000"))
    token_lamports -= wsol_delta_lamports

    # Diagnostics only: check whether a quote movement exists in any WSOL
    # balance (even if the RPC omitted owner metadata), and list other
    # wallet-owned token deltas without exposing wallet/account addresses.
    all_pre_wsol = sum((amount(x) or Decimal(0)) for x in pre if isinstance(x, dict) and x.get("mint") == "So11111111111111111111111111111111111111112")
    all_post_wsol = sum((amount(x) or Decimal(0)) for x in post if isinstance(x, dict) and x.get("mint") == "So11111111111111111111111111111111111111112")
    all_wsol_delta = int((all_post_wsol - all_pre_wsol) * Decimal("1000000000"))
    other_mints = {x.get("mint") for x in pre + post if isinstance(x, dict) and x.get("owner") == wallet_public_key and x.get("mint") not in {mint, "So11111111111111111111111111111111111111112"}}
    other_deltas = []
    for other_mint in sorted(x for x in other_mints if isinstance(x, str)):
        before, _ = total(pre, other_mint)
        after, _ = total(post, other_mint)
        if before is not None and after is not None and after != before:
            other_deltas.append(f"{other_mint}:{after-before}")

    wallet_delta = post_balances[wallet_index] - pre_balances[wallet_index]
    trade_delta = wallet_delta + token_lamports + fee
    other_positive_lamports = [
        f"{i}:{normalized_keys[i] if i < len(normalized_keys) else 'unknown'}:{post_balances[i]-pre_balances[i]}"
        for i in range(min(len(pre_balances), len(post_balances)))
        if i != wallet_index and post_balances[i] - pre_balances[i] > 0
    ][:8]
    if side == "buy" and trade_delta >= 0:
        return f"sol_delta_nonnegative_for_buy:native={trade_delta}:wsol_owned={wsol_delta_lamports}:wsol_all={all_wsol_delta}:wallet={wallet_delta}:other={other_deltas}:positive_accounts={other_positive_lamports}"
    if side == "sell" and trade_delta <= 0:
        return f"sol_delta_nonpositive_for_sell:native={trade_delta}:wsol_owned={wsol_delta_lamports}:wsol_all={all_wsol_delta}:wallet={wallet_delta}:other={other_deltas}:positive_accounts={other_positive_lamports}"
    return "fill_parser_rejected_unclassified_condition"



async def _transition(
    supabase_request: Callable[..., Awaitable[Any]],
    order_id: str,
    status: str,
    *,
    signature: str | None = None,
    error_code: str | None = None,
    chain_slot: int | None = None,
) -> dict:
    result = await supabase_request(
        "POST",
        "rpc/sniper_live_order_transition",
        payload={
            "p_order_id": order_id,
            "p_status": status,
            "p_signature": signature,
            "p_error_code": error_code,
            "p_chain_slot": chain_slot,
        },
    )
    if not isinstance(result, dict):
        raise LiveExecutionError("live_order_transition_unavailable")
    return result


def _entry_fill_price_drift_bps(reference_price_sol, fill):
    """Observed BUY execution price versus the selected feed tick; not a slippage limit.

    Uses the confirmed ledger's SOL and token amounts, with no quote or RPC.
    Invalid/unavailable references never affect execution or fill accounting.
    """
    try:
        ref = float(reference_price_sol)
        sol = float(fill.get("solAmount"))
        tokens = float(fill.get("tokenAmount"))
        if not all(math.isfinite(x) and x > 0 for x in (ref, sol, tokens)):
            return None
        drift = (sol / tokens / ref - 1.0) * 10_000.0
        return round(drift, 2) if math.isfinite(drift) else None
    except (AttributeError, TypeError, ValueError, OverflowError, ZeroDivisionError):
        return None


async def _apply_confirmed_fill(
    supabase_request, *, order_id, telegram_id, wallet_id, wallet_public_key,
    mint, side, signature, chain_slot, transaction_fetcher,
    entry_reference_price_sol=None, creation_slot=None,
):
    transaction = await transaction_fetcher(signature)
    if not transaction:
        return False
    if creation_slot is None:
        try:
            order_source = await supabase_request(
                "POST", "rpc/sniper_live_order_source_attribution_get",
                payload={"p_order_id": order_id},
            )
            if isinstance(order_source, dict):
                candidate_slot = order_source.get("creation_slot")
                if isinstance(candidate_slot, int) and not isinstance(candidate_slot, bool) and candidate_slot >= 0:
                    creation_slot = candidate_slot
        except Exception:
            creation_slot = None
    fill = extract_live_fill(
        transaction, wallet_public_key=wallet_public_key, mint=mint,
        side=side, creation_slot=creation_slot,
    )
    if not fill:
        reason = _fill_rejection_reason(
            transaction, wallet_public_key=wallet_public_key, mint=mint, side=side,
        )
        log.warning(
            "[Sniper] Confirmed fill not reconciled order=%s side=%s mint=%s reason=%s",
            order_id, side, mint, reason,
        )
        return False
    block_time = fill.get('blockTime')
    block_time_iso = datetime.fromtimestamp(block_time, tz=timezone.utc).isoformat() if isinstance(block_time, int) else None
    wallet_net_lamports = fill.get('walletNetLamports')
    fee_lamports = fill.get('feeLamports')
    if (
        not isinstance(telegram_id, int) or isinstance(telegram_id, bool) or telegram_id <= 0
        or not wallet_id
        or not isinstance(wallet_net_lamports, int) or isinstance(wallet_net_lamports, bool)
        or not isinstance(fee_lamports, int) or isinstance(fee_lamports, bool) or fee_lamports < 0
    ):
        return False
    direction = "incoming" if wallet_net_lamports > 0 else "outgoing" if wallet_net_lamports < 0 else "neutral"
    # Persist the exact native SOL wallet delta first. This RPC is idempotent;
    # if fill accounting later fails, the confirmed wallet movement remains
    # visible and the reconciler can safely retry both records.
    await supabase_request(
        "POST", "rpc/sniper_wallet_transaction_upsert",
        payload={
            "p_telegram_id": telegram_id,
            "p_wallet_id": wallet_id,
            "p_signature": signature,
            "p_slot": fill.get("slot") or chain_slot,
            "p_block_time": block_time,
            "p_net_lamports": wallet_net_lamports,
            "p_fee_lamports": fee_lamports,
            "p_direction": direction,
            "p_accounting_status": "confirmed",
        },
    )
    # Persist confirmed CREATE-slot classification for post-trade analysis.
    # This updates only Pre-Launch attribution and never changes fill amounts.
    if side == "buy" and isinstance(fill.get("creationSlot"), int):
        try:
            await supabase_request(
                "POST", "rpc/sniper_live_order_update_pre_launch_fill_attribution",
                payload={
                    "p_order_id": order_id,
                    "p_fill_attribution": {
                        "block0_applicable": fill.get("block0Applicable"),
                        "block0_fee_sol": fill.get("block0FeeSol"),
                        "block0_fee_status": fill.get("block0FeeStatus"),
                        "confirmed_transaction_slot": fill.get("slot"),
                    },
                },
            )
        except Exception as exc:
            log.warning(
                "[Sniper][PreLaunch] fill attribution update deferred order=%s reason=%s",
                order_id, type(exc).__name__,
            )
    fill_payload = {
        'p_order_id': order_id,
        'p_token_amount': fill['tokenAmount'],
        'p_sol_amount': fill['solAmount'],
        'p_fee_sol': fill['feeSol'],
        'p_chain_slot': fill.get('slot') or chain_slot,
        'p_block_time': block_time_iso,
    }
    if fill.get('quoteMint') and fill.get('quoteAmount') is not None:
        fill_payload.update({
            'p_quote_mint': fill['quoteMint'],
            'p_quote_amount': fill['quoteAmount'],
            'p_quote_decimals': fill['quoteDecimals'],
        })
        applied = await supabase_request(
            'POST', 'rpc/sniper_live_position_apply_fill_with_quote',
            payload=fill_payload,
        )
    else:
        applied = await supabase_request(
            'POST', 'rpc/sniper_live_position_apply_fill',
            payload=fill_payload,
        )
    if isinstance(applied, dict) and side == "buy":
        drift_bps = _entry_fill_price_drift_bps(entry_reference_price_sol, fill)
        if drift_bps is not None:
            log.info(
                "[Sniper] Live BUY confirmed execution drift order=%s mint=%s drift_bps=%.2f",
                order_id, mint, drift_bps,
            )
    return isinstance(applied, dict)


async def reconcile_unknown_live_orders(
    supabase_request, *, signature_status_fetcher=fetch_signature_status,
    transaction_fetcher=fetch_confirmed_transaction, limit=5,
) -> dict:
    rows = await supabase_request("POST", "rpc/sniper_live_unknown_orders", payload={})
    if not isinstance(rows, list):
        return {"checked": 0, "confirmed": 0, "failed": 0, "pending": 0, "errors": 1}
    checked = confirmed = failed = pending = errors = 0
    for order in rows[:max(1, min(int(limit), 20))]:
        if not isinstance(order, dict):
            continue
        checked += 1
        order_id = str(order.get("order_id") or "")
        signature = str(order.get("signature") or "")
        if not order_id:
            errors += 1
            continue
        try:
            if not signature:
                # Recover a signatureless BUY or SELL only from one unique,
                # confirmed wallet transaction matching this mint, side and time.
                # An empty/ambiguous history is inconclusive and keeps the lock.
                order_side = str(order.get("side") or "").lower()
                if order_side not in {"buy", "sell"}:
                    pending += 1
                    continue
                wallet = await supabase_request(
                    "POST", "rpc/sniper_live_order_wallet_get",
                    payload={"p_order_id": order_id},
                )
                if not isinstance(wallet, dict) or not wallet.get("publicKey") or not wallet.get("walletId"):
                    pending += 1
                    continue
                # Anchor reconciliation to the actual broadcast start when
                # available. The old 120s look-back could include a previous
                # successful SELL for the same mint and falsely classify it as
                # ambiguous activity for this still-signatureless order.
                order_started_at = order.get("broadcast_started_at") or order.get("created_at")
                started_dt = None
                if isinstance(order_started_at, str):
                    try:
                        started_dt = datetime.fromisoformat(order_started_at.replace("Z", "+00:00"))
                    except ValueError:
                        pass
                if started_dt is None:
                    pending += 1
                    continue
                if started_dt.tzinfo is None:
                    started_dt = started_dt.replace(tzinfo=timezone.utc)
                order_epoch = int(started_dt.timestamp())
                history_scan = await fetch_wallet_signatures_since_with_status(
                    str(wallet["publicKey"]), max(1, order_epoch - 5),
                )
                history = history_scan.get("signatures", []) if isinstance(history_scan, dict) else []
                candidates = []
                same_mint_activity = False
                target_mint = str(order.get("mint") or "")
                for item in history:
                    block_time = item.get("blockTime")
                    if item.get("err") is not None or not isinstance(block_time, int):
                        continue
                    # Transactions confirmed before this order began broadcasting
                    # cannot explain or make this order ambiguous.
                    if not order_epoch <= block_time <= order_epoch + 180:
                        continue
                    tx = await transaction_fetcher(str(item["signature"]))
                    if not isinstance(tx, dict) or not isinstance(tx.get("meta"), dict) or tx["meta"].get("err") is not None:
                        continue
                    meta = tx.get("meta") or {}
                    token_entries = (meta.get("preTokenBalances") or []) + (meta.get("postTokenBalances") or [])
                    # Only activity touching this mint can make a signatureless
                    # order ambiguous. Unrelated wallet transfers/swaps must not
                    # pin an otherwise recoverable position forever. If the mint
                    # appears but owner/delta parsing is incomplete, stay locked.
                    if any(
                        isinstance(entry, dict) and entry.get("mint") == target_mint
                        for entry in token_entries
                    ):
                        same_mint_activity = True
                    fill = extract_live_fill(
                        tx, wallet_public_key=str(wallet["publicKey"]),
                        mint=target_mint, side=order_side,
                    )
                    if fill and float(fill.get("tokenAmount") or 0) > 0:
                        candidates.append(item)
                if len(candidates) != 1:
                    # Release only after a complete wallet-history scan. A
                    # successful transaction involving this mint but lacking a
                    # uniquely attributable fill remains ambiguous; unrelated
                    # transactions no longer block recovery.
                    if (
                        not candidates
                        and not same_mint_activity
                        and history_scan.get("complete") is True
                    ):
                        await _transition(
                            supabase_request, order_id, "failed",
                            error_code="signatureless_order_absent_from_complete_wallet_history",
                        )
                        failed += 1
                    else:
                        pending += 1
                    continue
                recovered = candidates[0]
                recovered_signature = str(recovered["signature"])
                recovered_slot = recovered.get("slot") if isinstance(recovered.get("slot"), int) else None
                # A signatureless broadcast is still in the broadcasting
                # state. Move it through submitted before confirmed; the DB
                # transition graph intentionally forbids broadcasting->confirmed.
                if str(order.get("status") or "").lower() == "broadcasting":
                    await _transition(
                        supabase_request, order_id, "submitted",
                        signature=recovered_signature, chain_slot=recovered_slot,
                    )
                await _transition(
                    supabase_request, order_id, "confirmed",
                    signature=recovered_signature, chain_slot=recovered_slot,
                )
                applied = await _apply_confirmed_fill(
                    supabase_request, order_id=order_id,
                    telegram_id=int(order.get("telegram_id") or 0),
                    wallet_id=str(wallet["walletId"]),
                    wallet_public_key=str(wallet["publicKey"]),
                    mint=str(order.get("mint") or ""), side=order_side,
                    signature=recovered_signature, chain_slot=recovered_slot,
                    transaction_fetcher=transaction_fetcher,
                )
                if applied:
                    confirmed += 1
                else:
                    pending += 1
                continue

            chain_status = await signature_status_fetcher(signature)
            classified = classify_signature_status(chain_status)
            slot = chain_status.get("slot") if isinstance(chain_status, dict) and isinstance(chain_status.get("slot"), int) else None

            # Status history can be temporarily empty even when the transaction
            # was accepted and committed. Fall back to getTransaction before
            # leaving the order unknown. A null result is inconclusive, never a
            # reason to mark the order failed or to broadcast it again.
            if classified not in {"confirmed", "failed"}:
                # A timeout or an unavailable absence quorum is not a negative
                # chain result. Keep the original order locked in this case.
                if transaction_fetcher is fetch_confirmed_transaction:
                    transaction = await transaction_fetcher(signature, require_definitive_absence=True)
                else:
                    transaction = await transaction_fetcher(signature)
                meta = transaction.get("meta") if isinstance(transaction, dict) else None
                if isinstance(meta, dict) and "err" in meta:
                    classified = "failed" if meta.get("err") is not None else "confirmed"
                    tx_slot = transaction.get("slot")
                    if isinstance(tx_slot, int) and not isinstance(tx_slot, bool):
                        slot = tx_slot

            if classified not in {"confirmed", "failed"}:
                # PumpPortal Local signs with a recent blockhash and broadcasts
                # immediately. After a conservative 180s window the blockhash
                # lifetime has elapsed. Only release the order when both the
                # signature-history lookup and getTransaction returned null;
                # RPC errors raise and therefore keep the order locked.
                created_at = order.get("created_at")
                created_dt = None
                if isinstance(created_at, str):
                    try:
                        created_dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                    except ValueError:
                        created_dt = None
                if created_dt is not None:
                    if created_dt.tzinfo is None:
                        created_dt = created_dt.replace(tzinfo=timezone.utc)
                    age_seconds = (datetime.now(timezone.utc) - created_dt.astimezone(timezone.utc)).total_seconds()
                else:
                    age_seconds = 0
                if chain_status is None and transaction is None and age_seconds >= 180:
                    classified = "failed"
                    expiry_error = "signature_absent_after_blockhash_expiry"
                else:
                    pending += 1
                    continue
            else:
                expiry_error = None
            await _transition(
                supabase_request, order_id, classified, signature=signature,
                error_code=(
                    expiry_error or (
                        "confirmed_sell_chain_failure"
                        if str(order.get("side") or "").lower() == "sell"
                        else "chain_transaction_failed"
                    )
                ) if classified == "failed" else None,
                chain_slot=slot,
            )
            if classified == "confirmed":
                confirmed += 1
            else:
                failed += 1
        except Exception as exc:
            errors += 1
            log.warning("Unknown Live order reconciliation failed (%s)", type(exc).__name__)
        finally:
            try:
                await supabase_request("POST", "rpc/sniper_live_order_unknown_reconciliation_touch", payload={"p_order_id": order_id})
            except Exception:
                pass
    unknown_sell_orders = [
        {
            "order_id": str(order.get("order_id") or ""),
            "telegram_id": int(order.get("telegram_id") or 0),
            "mint": str(order.get("mint") or ""),
            "side": str(order.get("side") or "").lower(),
            "created_at": order.get("created_at"),
            "signature": order.get("signature"),
        }
        for order in rows
        if isinstance(order, dict)
        and str(order.get("side") or "").lower() == "sell"
        and order.get("order_id")
    ]
    result = {
        "checked": checked, "confirmed": confirmed, "failed": failed,
        "pending": pending, "errors": errors,
    }
    if unknown_sell_orders:
        result["unknown_sell_orders"] = unknown_sell_orders
        log.info(
            "[Sniper] Unknown SELL rows shared count=%s candidates=%s",
            len(unknown_sell_orders),
            [
                {
                    "order": item.get("order_id"),
                    "telegram_id": item.get("telegram_id"),
                    "mint": item.get("mint"),
                    "created_at": item.get("created_at"),
                    "signature_present": bool(str(item.get("signature") or "").strip()),
                }
                for item in unknown_sell_orders
            ],
        )
    return result

async def reconcile_confirmed_live_orders(supabase_request, *, transaction_fetcher=fetch_confirmed_transaction, limit=5):
    rows = await supabase_request("POST", "rpc/sniper_live_unfilled_confirmed_orders", payload={})
    if not isinstance(rows, list):
        return {"checked": 0, "applied": 0, "pending": 0, "errors": 1}
    checked = applied = pending = errors = 0
    for order in rows[:max(1, min(int(limit), 20))]:
        if not isinstance(order, dict):
            continue
        checked += 1
        order_id = str(order.get("order_id") or "")
        signature = str(order.get("signature") or "")
        mint = str(order.get("mint") or "")
        side = str(order.get("side") or "")
        if not order_id or not signature or not mint or side not in {"buy", "sell"}:
            errors += 1
            continue
        try:
            wallet = await supabase_request("POST", "rpc/sniper_live_order_wallet_get", payload={"p_order_id": order_id})
            if not isinstance(wallet, dict) or not wallet.get("publicKey"):
                errors += 1
                continue
            if transaction_fetcher is fetch_confirmed_transaction:
                async def fetch_once(sig):
                    return await fetch_confirmed_transaction(sig, attempts=1)
                fetcher = fetch_once
            else:
                fetcher = transaction_fetcher
            filled = await _apply_confirmed_fill(
                supabase_request, order_id=order_id, telegram_id=int(order.get("telegram_id") or 0),
                wallet_id=str(wallet.get("walletId") or ""),
                wallet_public_key=str(wallet["publicKey"]),
                mint=mint, side=side, signature=signature,
                chain_slot=order.get("chain_slot") if isinstance(order.get("chain_slot"), int) else None,
                transaction_fetcher=fetcher,
            )
            if filled:
                applied += 1
            else:
                pending += 1
        except Exception as exc:
            errors += 1
            log.warning("Live fill reconciliation failed (%s)", type(exc).__name__)
        finally:
            try:
                await supabase_request("POST", "rpc/sniper_live_order_fill_reconciliation_touch", payload={"p_order_id": order_id})
            except Exception:
                pass
    return {"checked": checked, "applied": applied, "pending": pending, "errors": errors}

async def _close_external_zero_balance_position(
    supabase_request, *, order_id: str, position_id: str, mint: str,
    wallet: dict, expected_quantity: Any, chain_failure_verified: bool,
) -> bool:
    """Close only after an exact on-chain zero balance and no pending order."""
    try:
        balance = await get_wallet_token_balance(str(wallet["publicKey"]), mint)
    except Exception as exc:
        # A failed balance read is not proof of zero holdings. Keep the position
        # and slot protected; the reconciliation worker may retry later.
        log.warning(
            "[Sniper] External zero-balance reconciliation deferred order=%s mint=%s reason=%s",
            order_id,
            mint,
            str(exc)[:120] if isinstance(exc, LiveExecutionError) else type(exc).__name__,
        )
        return False
    raw_amount = str(balance.get("rawAmount", "")) if isinstance(balance, dict) else ""
    decimals = balance.get("decimals") if isinstance(balance, dict) else None
    if raw_amount != "0" or not isinstance(decimals, int) or isinstance(decimals, bool):
        return False
    second = await get_wallet_token_balance(str(wallet["publicKey"]), mint)
    if (
        not isinstance(second, dict) or str(second.get("rawAmount", "")) != "0"
        or second.get("decimals") != decimals
        or second.get("balanceScope") == "canonical_positive_lower_bound"
        or balance.get("balanceScope") == "canonical_positive_lower_bound"
    ):
        return False
    result = await supabase_request(
        "POST", "rpc/sniper_live_position_close_external_zero_balance",
        payload={
            "p_position_id": position_id,
            "p_order_id": order_id,
            "p_expected_quantity": str(expected_quantity),
            "p_observed_raw_amount": "0",
            "p_observed_decimals": decimals,
            "p_chain_failure_verified": bool(chain_failure_verified),
        },
    )
    closed = isinstance(result, dict) and result.get("closed") is True
    if closed:
        log.warning(
            "[Sniper] Position externally reconciled closed after exact zero token balance position=%s mint=%s order=%s chain_failure_verified=%s",
            position_id, mint, order_id, chain_failure_verified,
        )
    return closed



async def reconcile_external_failed_sell_fills(
    supabase_request, *, signature_status_fetcher=fetch_signature_status,
    transaction_fetcher=fetch_confirmed_transaction, limit=3,
) -> dict:
    """Apply a verified external SELL, using wallet history when trade-feed coverage is absent."""
    try:
        rows = await supabase_request(
            "POST", "rpc/sniper_live_external_failed_sell_candidates", payload={}
        )
    except Exception as exc:
        log.info(
            "[Sniper] External failed-SELL reconciliation unavailable (%s)",
            type(exc).__name__,
        )
        return {"checked": 0, "applied": 0, "pending": 0, "errors": 1}
    if not isinstance(rows, list):
        return {"checked": 0, "applied": 0, "pending": 0, "errors": 1}
    checked = applied = pending = errors = 0

    async def fetch_once(signature):
        if transaction_fetcher is fetch_confirmed_transaction:
            return await fetch_confirmed_transaction(signature, attempts=1)
        return await transaction_fetcher(signature)

    def parse_time(value):
        if not isinstance(value, str) or not value.strip():
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except (TypeError, ValueError, OverflowError):
            return None

    for candidate in rows[:max(1, min(int(limit), 10))]:
        if not isinstance(candidate, dict):
            continue
        checked += 1
        failed_order_id = str(candidate.get("failed_order_id") or "")
        failed_signature = str(candidate.get("failed_order_signature") or "").strip()
        position_id = str(candidate.get("position_id") or "")
        wallet_id = str(candidate.get("wallet_id") or "")
        mint = str(candidate.get("mint") or "")
        signature = str(candidate.get("signature") or "").strip()
        expected_quantity = candidate.get("expected_quantity")
        event_token_amount = candidate.get("event_token_amount")
        event_at = parse_time(candidate.get("event_at"))
        failed_created_at = parse_time(candidate.get("failed_order_created_at"))
        if (
            not all((failed_order_id, failed_signature, position_id, wallet_id, mint))
            or expected_quantity is None or failed_created_at is None
        ):
            pending += 1
            continue

        try:
            expected = Decimal(str(expected_quantity))
            if not expected.is_finite() or expected <= 0:
                pending += 1
                continue

            wallet = await supabase_request(
                "POST", "rpc/sniper_live_order_wallet_get",
                payload={"p_order_id": failed_order_id},
            )
            if (
                not isinstance(wallet, dict)
                or str(wallet.get("walletId") or "") != wallet_id
                or not wallet.get("publicKey")
                or wallet.get("orderStatus") != "failed"
                or str(wallet.get("signature") or "").strip() != failed_signature
                or wallet.get("hasFill") is True
            ):
                pending += 1
                continue

            failed_status = await signature_status_fetcher(failed_signature)
            if classify_signature_status(failed_status) != "failed":
                pending += 1
                continue

            chain_discovered = False
            cached_transaction = None
            if not signature or event_token_amount is None or event_at is None:
                # The mint-specific Helius trade subscription is deliberately short-lived.
                # A later wallet-originated swap can therefore be absent from token_trades.
                # Scan the managed wallet's confirmed history and require a complete scan
                # plus exactly one full-position SELL before recording any event.
                history_scan = await fetch_wallet_signatures_since_with_status(
                    str(wallet["publicKey"]),
                    max(1, int(failed_created_at.timestamp()) - 5),
                    max_pages=5,
                )
                history = history_scan.get("signatures", []) if isinstance(history_scan, dict) else []
                if not isinstance(history, list) or not isinstance(history_scan, dict) or history_scan.get("complete") is not True:
                    pending += 1
                    continue

                discovered = []
                for item in history:
                    if not isinstance(item, dict):
                        continue
                    history_signature = str(item.get("signature") or "").strip()
                    history_block_time = item.get("blockTime")
                    if (
                        not history_signature or history_signature == failed_signature
                        or item.get("err") is not None
                        or not isinstance(history_block_time, int)
                        or isinstance(history_block_time, bool)
                        or history_block_time < int(failed_created_at.timestamp()) - 5
                    ):
                        continue
                    external_status = await signature_status_fetcher(history_signature)
                    if classify_signature_status(external_status) != "confirmed":
                        continue
                    transaction = await fetch_once(history_signature)
                    meta = transaction.get("meta") if isinstance(transaction, dict) else None
                    slot = transaction.get("slot") if isinstance(transaction, dict) else None
                    block_time = transaction.get("blockTime") if isinstance(transaction, dict) else None
                    if (
                        not isinstance(meta, dict) or "err" not in meta or meta.get("err") is not None
                        or not isinstance(slot, int) or isinstance(slot, bool) or slot <= 0
                        or not isinstance(block_time, int) or isinstance(block_time, bool) or block_time <= 0
                        or block_time < int(failed_created_at.timestamp()) - 5
                    ):
                        continue
                    fill = extract_live_fill(
                        transaction, wallet_public_key=str(wallet["publicKey"]),
                        mint=mint, side="sell",
                    )
                    if not isinstance(fill, dict) or fill.get("quoteMint") is not None:
                        continue
                    try:
                        filled_tokens = Decimal(str(fill.get("tokenAmount")))
                        filled_sol = Decimal(str(fill.get("solAmount")))
                        fee_sol = Decimal(str(fill.get("feeSol")))
                    except (InvalidOperation, TypeError, ValueError):
                        continue
                    if (
                        not filled_tokens.is_finite() or filled_tokens != expected
                        or not filled_sol.is_finite() or filled_sol <= 0
                        or not fee_sol.is_finite() or fee_sol < 0
                    ):
                        continue
                    candidate_event_at = datetime.fromtimestamp(block_time, tz=timezone.utc)
                    if candidate_event_at < failed_created_at:
                        continue
                    discovered.append({
                        "signature": history_signature,
                        "event_at": candidate_event_at,
                        "token_amount": filled_tokens,
                        "transaction": transaction,
                    })

                if len(discovered) != 1:
                    pending += 1
                    continue
                selected = discovered[0]
                signature = selected["signature"]
                event_at = selected["event_at"]
                event_token_amount = selected["token_amount"]
                cached_transaction = selected["transaction"]
                chain_discovered = True

            if (
                not signature or signature == failed_signature
                or event_token_amount is None or event_at is None
                or event_at < failed_created_at
            ):
                pending += 1
                continue
            try:
                event_amount = Decimal(str(event_token_amount))
                if not event_amount.is_finite() or event_amount <= 0 or event_amount != expected:
                    pending += 1
                    continue
            except (InvalidOperation, TypeError, ValueError):
                pending += 1
                continue

            external_status = await signature_status_fetcher(signature)
            if classify_signature_status(external_status) != "confirmed":
                pending += 1
                continue

            transaction = cached_transaction or await fetch_once(signature)
            meta = transaction.get("meta") if isinstance(transaction, dict) else None
            if not isinstance(meta, dict) or "err" not in meta or meta.get("err") is not None:
                pending += 1
                continue
            block_time = transaction.get("blockTime")
            slot = transaction.get("slot")
            if (
                not isinstance(block_time, int) or isinstance(block_time, bool) or block_time <= 0
                or not isinstance(slot, int) or isinstance(slot, bool) or slot <= 0
                or abs(block_time - int(event_at.timestamp())) > 10
                or block_time < int(failed_created_at.timestamp()) - 5
            ):
                pending += 1
                continue

            fill = extract_live_fill(
                transaction, wallet_public_key=str(wallet["publicKey"]),
                mint=mint, side="sell",
            )
            if not isinstance(fill, dict) or fill.get("quoteMint") is not None:
                pending += 1
                continue
            try:
                filled_tokens = Decimal(str(fill.get("tokenAmount")))
                filled_sol = Decimal(str(fill.get("solAmount")))
                fee_sol = Decimal(str(fill.get("feeSol")))
                if (
                    not filled_tokens.is_finite() or filled_tokens != event_amount
                    or not filled_sol.is_finite() or filled_sol <= 0
                    or not fee_sol.is_finite() or fee_sol < 0
                ):
                    pending += 1
                    continue
            except (InvalidOperation, TypeError, ValueError):
                pending += 1
                continue

            current_balance = await get_wallet_token_balance(str(wallet["publicKey"]), mint)
            if (
                not isinstance(current_balance, dict)
                or str(current_balance.get("rawAmount", "")) != "0"
                or not isinstance(current_balance.get("decimals"), int)
                or isinstance(current_balance.get("decimals"), bool)
            ):
                pending += 1
                continue

            if chain_discovered:
                recorded = await supabase_request(
                    "POST", "rpc/sniper_live_external_sell_trade_event_record",
                    payload={
                        "p_mint": mint,
                        "p_signature": signature,
                        "p_trader": str(wallet["publicKey"]),
                        "p_token_amount": str(filled_tokens),
                        "p_sol_amount": str(filled_sol),
                        "p_event_at": event_at.isoformat(),
                    },
                )
                if not isinstance(recorded, dict) or recorded.get("recorded") is not True:
                    pending += 1
                    continue

            result = await supabase_request(
                "POST", "rpc/sniper_live_position_apply_external_sell_fill",
                payload={
                    "p_failed_order_id": failed_order_id,
                    "p_position_id": position_id,
                    "p_expected_quantity": str(expected),
                    "p_signature": signature,
                    "p_token_amount": str(filled_tokens),
                    "p_sol_amount": str(filled_sol),
                    "p_fee_sol": str(fee_sol),
                    "p_chain_slot": slot,
                    "p_block_time": datetime.fromtimestamp(block_time, tz=timezone.utc).isoformat(),
                    "p_event_at": event_at.isoformat(),
                },
            )
            if isinstance(result, dict) and result.get("applied") is True:
                applied += 1
                log.warning(
                    "[Sniper] External confirmed SELL fill reconciled position=%s mint=%s failed_order=%s signature=%s tokens=%s sol=%s chain_discovered=%s",
                    position_id, mint, failed_order_id, signature,
                    str(filled_tokens), str(filled_sol), chain_discovered,
                )
            else:
                pending += 1
        except Exception as exc:
            errors += 1
            log.warning(
                "[Sniper] External failed-SELL reconciliation deferred order=%s mint=%s (%s)",
                failed_order_id, mint, type(exc).__name__,
            )
    return {"checked": checked, "applied": applied, "pending": pending, "errors": errors}

async def _reconcile_full_external_sell_without_owner_index(
    supabase_request, candidate, *, expected, opened_at,
    signature_status_fetcher, transaction_fetcher, historical_closed_at=None,
):
    """Prove a full position SELL through the actual canonical token account.

    No empty wallet/ATA inference. Only a confirmed transaction consuming the
    exact outstanding ledger quantity and crediting SOL can close this position.
    """
    from solders.pubkey import Pubkey
    from sniper_execution import _solana_rpc_call, SPL_TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID

    public_key = str(candidate["public_key"])
    mint = str(candidate["mint"])
    position_id = str(candidate["position_id"])
    mint_info = await _solana_rpc_call(
        "getAccountInfo", [mint, {"encoding": "jsonParsed", "commitment": "confirmed"}]
    )
    mint_value = mint_info.get("value") if isinstance(mint_info, dict) else None
    token_program = mint_value.get("owner") if isinstance(mint_value, dict) else None
    if token_program not in (SPL_TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID):
        return False
    ata = str(Pubkey.find_program_address(
        [bytes(Pubkey.from_string(public_key)), bytes(Pubkey.from_string(token_program)),
         bytes(Pubkey.from_string(mint))],
        Pubkey.from_string("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"),
    )[0])
    scan = await fetch_wallet_signatures_since_with_status(
        ata, max(1, int(opened_at.timestamp()) - 5), max_pages=1,
    )
    if not isinstance(scan, dict) or scan.get("complete") is not True:
        return False
    history = scan.get("signatures")
    if not isinstance(history, list) or len(history) > 50:
        return False
    known = set(candidate.get("known_order_signatures") or []) | set(candidate.get("reconciled_signatures") or [])
    matches = []
    for item in history:
        if not isinstance(item, dict) or item.get("err") is not None:
            continue
        signature = item.get("signature")
        if not isinstance(signature, str) or not signature or signature in known:
            continue
        when = item.get("blockTime")
        if not isinstance(when, int) or isinstance(when, bool) or when < int(opened_at.timestamp()):
            continue
        status = await signature_status_fetcher(signature)
        if classify_signature_status(status) != "confirmed":
            continue
        tx = (await fetch_confirmed_transaction(signature, attempts=1)
              if transaction_fetcher is fetch_confirmed_transaction else await transaction_fetcher(signature))
        meta = tx.get("meta") if isinstance(tx, dict) else None
        if not isinstance(meta, dict) or "err" not in meta or meta["err"] is not None:
            continue
        slot, block_time = tx.get("slot"), tx.get("blockTime")
        if (not isinstance(slot, int) or isinstance(slot, bool) or slot<=0
                or not isinstance(block_time, int) or isinstance(block_time, bool)
                or block_time < opened_at.timestamp()
                or (historical_closed_at is not None and block_time > historical_closed_at.timestamp())):
            continue
        message = (tx.get("transaction") or {}).get("message")
        if not isinstance(message, dict):
            continue
        raw_keys = message.get("accountKeys") or []
        keys = [key.get("pubkey") if isinstance(key, dict) else key for key in raw_keys]
        header = message.get("header") or {}
        signers = header.get("numRequiredSignatures")
        if not isinstance(signers, int) or public_key not in keys[:signers]:
            continue
        loaded = meta.get("loadedAddresses") or {}
        keys += list(loaded.get("writable") or []) + list(loaded.get("readonly") or [])
        if ata not in keys:
            continue
        ata_index = keys.index(ata)
        def amount_at(entries):
            if not isinstance(entries, list):
                return None
            found = [entry for entry in entries if isinstance(entry, dict) and entry.get("accountIndex")==ata_index]
            if len(found)!=1 or found[0].get("owner")!=public_key or found[0].get("mint")!=mint:
                return None
            ui = found[0].get("uiTokenAmount") or {}
            raw, decimals = ui.get("amount"), ui.get("decimals")
            if (not isinstance(raw,str) or not raw.isdigit() or not isinstance(decimals,int)
                    or isinstance(decimals,bool) or not 0<=decimals<=18):
                return None
            return Decimal(raw).scaleb(-decimals)
        before = amount_at(meta.get("preTokenBalances"))
        after = amount_at(meta.get("postTokenBalances"))
        # Missing post entry is only valid for a closed account with zero lamports.
        if after is None:
            post_tokens=meta.get("postTokenBalances")
            lamports=meta.get("postBalances")
            if (isinstance(post_tokens,list) and not any(isinstance(e,dict) and e.get("accountIndex")==ata_index for e in post_tokens)
                    and isinstance(lamports,list) and ata_index<len(lamports) and lamports[ata_index]==0):
                after=Decimal(0)
        if before != expected or after != 0:
            continue
        fill=extract_live_fill(tx,wallet_public_key=public_key,mint=mint,side="sell")
        if not isinstance(fill,dict) or fill.get("quoteMint") is not None:
            continue
        try:
            tokens,sol,fee=(Decimal(str(fill.get(key))) for key in ("tokenAmount","solAmount","feeSol"))
        except (InvalidOperation,TypeError,ValueError):
            continue
        if tokens!=expected or not sol.is_finite() or sol<=0 or not fee.is_finite() or fee<0:
            continue
        event_at=datetime.fromtimestamp(block_time,tz=timezone.utc).isoformat()
        matches.append({"signature":signature,"token_amount":str(tokens),"sol_amount":str(sol),
                        "fee_sol":str(fee),"chain_slot":slot,"block_time":event_at,"event_at":event_at})
    if len(matches)!=1:
        return False
    result=await supabase_request(
        "POST", ("rpc/sniper_live_position_apply_historical_external_sale" if historical_closed_at is not None
                 else "rpc/sniper_live_position_apply_external_full_sale_evidence"),
        payload={"p_position_id":position_id,"p_expected_quantity":str(expected),"p_fills":matches},
    )
    if isinstance(result,dict) and result.get("applied") is True:
        log.warning("[Sniper] External full SELL reconciled from confirmed ATA transaction position=%s mint=%s signature=%s",
                    position_id,mint,matches[0]["signature"])
        return True
    return False


async def reconcile_external_partial_sell_fills(
    supabase_request, *, signature_status_fetcher=fetch_signature_status,
    transaction_fetcher=fetch_confirmed_transaction, limit=3,
) -> dict:
    """Apply unlinked partial SELLs only when confirmed chain deltas exactly explain wallet balance."""
    try:
        rows = await supabase_request(
            "POST", "rpc/sniper_live_external_sell_balance_mismatch_candidates", payload={}
        )
    except Exception as exc:
        log.info(
            "[Sniper] External partial-SELL reconciliation unavailable (%s)",
            type(exc).__name__,
        )
        return {"checked": 0, "applied": 0, "pending": 0, "errors": 1}
    if not isinstance(rows, list):
        return {"checked": 0, "applied": 0, "pending": 0, "errors": 1}

    checked = applied = pending = errors = 0

    async def fetch_once(signature):
        if transaction_fetcher is fetch_confirmed_transaction:
            return await fetch_confirmed_transaction(signature, attempts=1)
        return await transaction_fetcher(signature)

    def parse_time(value):
        if not isinstance(value, str) or not value.strip():
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except (TypeError, ValueError, OverflowError):
            return None

    for candidate in rows[:max(1, min(int(limit), 10))]:
        if not isinstance(candidate, dict):
            continue
        checked += 1
        position_id = str(candidate.get("position_id") or "")
        wallet_id = str(candidate.get("wallet_id") or "")
        mint = str(candidate.get("mint") or "")
        public_key = str(candidate.get("public_key") or "")
        opened_at = parse_time(candidate.get("opened_at"))
        try:
            expected = Decimal(str(candidate.get("expected_quantity")))
            if (
                not all((position_id, wallet_id, mint, public_key))
                or opened_at is None or not expected.is_finite() or expected <= 0
            ):
                pending += 1
                continue

            try:
                balance = await get_wallet_token_balance(public_key, mint)
            except LiveExecutionError as exc:
                if str(exc) not in {
                    "solana_rpc_request_inconclusive", "solana_token_mint_program_unverified",
                    "solana_token_program_accounts_response_invalid",
                }:
                    raise
                # Indexed RPC outages cannot prove zero. An independently verified
                # full external transaction can nevertheless reconcile this ledger.
                if await _reconcile_full_external_sell_without_owner_index(
                    supabase_request, candidate, expected=expected, opened_at=opened_at,
                    signature_status_fetcher=signature_status_fetcher,
                    transaction_fetcher=transaction_fetcher,
                ):
                    applied += 1
                else:
                    pending += 1
                continue
            if (
                not isinstance(balance, dict)
                or not isinstance(balance.get("decimals"), int)
                or isinstance(balance.get("decimals"), bool)
                or not 0 <= balance["decimals"] <= 18
                or balance.get("balanceScope") == "canonical_positive_lower_bound"
            ):
                pending += 1
                continue
            raw_balance = Decimal(str(balance.get("rawAmount")))
            if not raw_balance.is_finite() or raw_balance < 0 or raw_balance != raw_balance.to_integral_value():
                pending += 1
                continue
            wallet_balance = raw_balance.scaleb(-balance["decimals"])
            if wallet_balance >= expected:
                # A higher wallet balance is not a SELL accounting discrepancy.
                continue
            delta = expected - wallet_balance
            if delta <= 0:
                continue

            # A second authoritative whole-wallet read can prove an empty holding,
            # not a realized sale. Free the trading slot via quarantine while
            # retaining cost/quantity until confirmed transaction evidence arrives.
            if wallet_balance == 0:
                zero_check = await get_wallet_token_balance(public_key, mint)
                if (
                    not isinstance(zero_check, dict)
                    or zero_check.get("balanceScope") == "canonical_positive_lower_bound"
                    or str(zero_check.get("rawAmount")) != "0"
                    or zero_check.get("decimals") != balance.get("decimals")
                    or balance.get("balanceScope") == "canonical_positive_lower_bound"
                ):
                    pending += 1
                    continue
                try:
                    await supabase_request(
                        "POST", "rpc/sniper_live_position_quarantine_external_zero",
                        payload={"p_position_id": position_id,
                                 "p_expected_quantity": str(expected),
                                 "p_observed_decimals": balance["decimals"]},
                    )
                except Exception as exc:
                    log.info("[Sniper] External zero quarantine unavailable (%s)", type(exc).__name__)

            known_signatures = {
                str(value).strip()
                for value in (candidate.get("known_order_signatures") or [])
                if str(value).strip()
            }
            reconciled_signatures = {
                str(value).strip()
                for value in (candidate.get("reconciled_signatures") or [])
                if str(value).strip()
            }
            events = candidate.get("events") or []
            if isinstance(events, str):
                try:
                    events = json.loads(events)
                except (TypeError, ValueError):
                    events = []
            if not isinstance(events, list):
                events = []

            feed_events = []
            for event in events:
                if not isinstance(event, dict):
                    continue
                signature = str(event.get("signature") or "").strip()
                event_at = parse_time(event.get("event_at"))
                try:
                    token_amount = Decimal(str(event.get("token_amount")))
                except (InvalidOperation, TypeError, ValueError):
                    continue
                if (
                    not signature or signature in known_signatures
                    or signature in reconciled_signatures
                    or event_at is None or event_at < opened_at
                    or not token_amount.is_finite() or token_amount <= 0
                ):
                    continue
                feed_events.append({
                    "signature": signature,
                    "token_amount": token_amount,
                    "event_at": event_at,
                })

            verified_fills = []

            async def verify_transaction(signature, *, expected_tokens=None, expected_event_at=None):
                status = await signature_status_fetcher(signature)
                if classify_signature_status(status) != "confirmed":
                    return None
                transaction = await fetch_once(signature)
                meta = transaction.get("meta") if isinstance(transaction, dict) else None
                slot = transaction.get("slot") if isinstance(transaction, dict) else None
                block_time = transaction.get("blockTime") if isinstance(transaction, dict) else None
                if (
                    not isinstance(meta, dict) or "err" not in meta or meta.get("err") is not None
                    or not isinstance(slot, int) or isinstance(slot, bool) or slot <= 0
                    or not isinstance(block_time, int) or isinstance(block_time, bool) or block_time <= 0
                    or block_time < int(opened_at.timestamp()) - 5
                ):
                    return None
                if (
                    expected_event_at is not None
                    and abs(block_time - int(expected_event_at.timestamp())) > 10
                ):
                    return None
                fill = extract_live_fill(
                    transaction, wallet_public_key=public_key, mint=mint, side="sell",
                )
                if not isinstance(fill, dict) or fill.get("quoteMint") is not None:
                    return None
                try:
                    token_amount = Decimal(str(fill.get("tokenAmount")))
                    sol_amount = Decimal(str(fill.get("solAmount")))
                    fee_sol = Decimal(str(fill.get("feeSol")))
                except (InvalidOperation, TypeError, ValueError):
                    return None
                if (
                    not token_amount.is_finite() or token_amount <= 0
                    or (expected_tokens is not None and token_amount != expected_tokens)
                    or not sol_amount.is_finite() or sol_amount <= 0
                    or not fee_sol.is_finite() or fee_sol < 0
                ):
                    return None
                chain_event_at = datetime.fromtimestamp(block_time, tz=timezone.utc)
                return {
                    "signature": signature,
                    "token_amount": str(token_amount),
                    "sol_amount": str(sol_amount),
                    "fee_sol": str(fee_sol),
                    "chain_slot": slot,
                    "block_time": chain_event_at.isoformat(),
                    "event_at": chain_event_at.isoformat(),
                }

            feed_total = sum((event["token_amount"] for event in feed_events), Decimal("0"))
            if feed_events and feed_total == delta:
                # The feed is only a candidate index; every transaction is independently verified.
                for event in feed_events:
                    fill = await verify_transaction(
                        event["signature"],
                        expected_tokens=event["token_amount"],
                        expected_event_at=event["event_at"],
                    )
                    if fill is None:
                        verified_fills = []
                        break
                    verified_fills.append(fill)
            else:
                # The short-lived trade feed may have pruned older partial SELLs.
                # Require a complete wallet-history scan before accepting a reconstructed set.
                history_scan = await fetch_wallet_signatures_since_with_status(
                    public_key, max(1, int(opened_at.timestamp()) - 5), max_pages=10,
                )
                history = history_scan.get("signatures", []) if isinstance(history_scan, dict) else []
                if (
                    not isinstance(history, list)
                    or not isinstance(history_scan, dict)
                    or history_scan.get("complete") is not True
                ):
                    pending += 1
                    continue
                for item in history:
                    if not isinstance(item, dict):
                        continue
                    signature = str(item.get("signature") or "").strip()
                    history_block_time = item.get("blockTime")
                    if (
                        not signature or signature in known_signatures
                        or signature in reconciled_signatures
                        or item.get("err") is not None
                        or not isinstance(history_block_time, int)
                        or isinstance(history_block_time, bool)
                        or history_block_time < int(opened_at.timestamp()) - 5
                    ):
                        continue
                    fill = await verify_transaction(signature)
                    if fill is not None:
                        verified_fills.append(fill)

            verified_total = sum(
                (Decimal(item["token_amount"]) for item in verified_fills), Decimal("0")
            )
            if not verified_fills or verified_total != delta:
                pending += 1
                continue

            # Re-read immediately before the accounting RPC to narrow the chain/DB race window.
            confirmed_balance = await get_wallet_token_balance(public_key, mint)
            if (
                not isinstance(confirmed_balance, dict)
                or confirmed_balance.get("decimals") != balance.get("decimals")
                or confirmed_balance.get("balanceScope") == "canonical_positive_lower_bound"
            ):
                pending += 1
                continue
            confirmed_raw_balance = Decimal(str(confirmed_balance.get("rawAmount")))
            if (
                not confirmed_raw_balance.is_finite()
                or confirmed_raw_balance != raw_balance
            ):
                pending += 1
                continue

            result = await supabase_request(
                "POST", "rpc/sniper_live_position_apply_external_partial_sell_fills",
                payload={
                    "p_position_id": position_id,
                    "p_expected_quantity": str(expected),
                    "p_verified_wallet_balance": str(wallet_balance),
                    "p_fills": verified_fills,
                },
            )
            if isinstance(result, dict) and result.get("applied") is True:
                applied += 1
                log.warning(
                    "[Sniper] External partial SELL fills reconciled position=%s mint=%s fills=%s tokens=%s remaining=%s signatures=%s",
                    position_id, mint, len(verified_fills), str(verified_total),
                    str(wallet_balance),
                    ",".join(item["signature"] for item in verified_fills),
                )
            else:
                pending += 1
        except Exception as exc:
            errors += 1
            log.warning(
                "[Sniper] External partial-SELL reconciliation deferred position=%s mint=%s (%s)",
                position_id, mint, type(exc).__name__,
            )
        finally:
            if position_id:
                try:
                    await supabase_request(
                        "POST", "rpc/sniper_live_external_balance_check_touch",
                        payload={"p_position_id": position_id},
                    )
                except Exception:
                    pass
    return {"checked": checked, "applied": applied, "pending": pending, "errors": errors}


async def reconcile_failed_signed_sell_orders(
    supabase_request, *, signature_status_fetcher=fetch_signature_status,
    transaction_fetcher=fetch_confirmed_transaction, limit=5,
) -> dict:
    """Reconcile signed FAILED SELLs, including externally removed zero balances."""
    rows = await supabase_request(
        "POST", "rpc/sniper_live_failed_signed_sell_orders", payload={}
    )
    if not isinstance(rows, list):
        return {"checked": 0, "confirmed": 0, "applied": 0, "closed": 0, "pending": 0, "errors": 1}
    checked = confirmed = applied = closed = pending = errors = 0
    for order in rows[:max(1, min(int(limit), 20))]:
        if not isinstance(order, dict):
            continue
        checked += 1
        order_id = str(order.get("order_id") or "")
        signature = str(order.get("signature") or "").strip()
        mint = str(order.get("mint") or "")
        position_id = str(order.get("position_id") or "")
        expected_quantity = order.get("expected_quantity")
        try:
            if not order_id or not signature or not mint or not position_id or expected_quantity is None:
                pending += 1
                continue
            wallet = await supabase_request(
                "POST", "rpc/sniper_live_order_wallet_get",
                payload={"p_order_id": order_id},
            )
            if (
                not isinstance(wallet, dict)
                or not wallet.get("walletId")
                or not wallet.get("publicKey")
                or wallet.get("orderStatus") != "failed"
                or str(wallet.get("signature") or "").strip() != signature
            ):
                pending += 1
                continue

            chain_status = await signature_status_fetcher(signature)
            classified = classify_signature_status(chain_status)
            chain_slot = (
                chain_status.get("slot")
                if isinstance(chain_status, dict)
                and isinstance(chain_status.get("slot"), int)
                and not isinstance(chain_status.get("slot"), bool)
                else order.get("chain_slot")
            )
            transaction = None
            if classified != "confirmed":
                transaction = await transaction_fetcher(signature)
                meta = transaction.get("meta") if isinstance(transaction, dict) else None
                if isinstance(meta, dict) and "err" in meta:
                    classified = "failed" if meta.get("err") is not None else "confirmed"
                    tx_slot = transaction.get("slot")
                    if isinstance(tx_slot, int) and not isinstance(tx_slot, bool):
                        chain_slot = tx_slot

            log.info(
                "[Sniper] Failed signed SELL chain reconciliation order=%s mint=%s classification=%s transaction_present=%s slot=%s",
                order_id, mint, classified or "inconclusive",
                transaction is not None, chain_slot,
            )
            if classified == "failed":
                if await _close_external_zero_balance_position(
                    supabase_request, order_id=order_id, position_id=position_id,
                    mint=mint, wallet=wallet, expected_quantity=expected_quantity,
                    chain_failure_verified=True,
                ):
                    closed += 1
                continue
            if classified != "confirmed":
                pending += 1
                continue

            await _transition(
                supabase_request, order_id, "confirmed",
                signature=signature, chain_slot=chain_slot,
                error_code="chain_reconciled_confirmed",
            )
            confirmed += 1

            async def cached_transaction_fetcher(requested_signature):
                if requested_signature == signature and transaction is not None:
                    return transaction
                return await transaction_fetcher(requested_signature)

            filled = await _apply_confirmed_fill(
                supabase_request, order_id=order_id,
                telegram_id=int(order.get("telegram_id") or 0),
                wallet_id=str(wallet["walletId"]),
                wallet_public_key=str(wallet["publicKey"]),
                mint=mint, side="sell", signature=signature,
                chain_slot=chain_slot,
                transaction_fetcher=cached_transaction_fetcher,
            )
            if filled:
                applied += 1
            else:
                pending += 1
        except Exception as exc:
            reason = str(exc)[:120] if isinstance(exc, LiveExecutionError) else type(exc).__name__
            if isinstance(exc, LiveExecutionError) and (
                "inconclusive" in str(exc).lower()
                or "unavailable" in str(exc).lower()
                or "timeout" in str(exc).lower()
            ):
                pending += 1
                log.warning(
                    "[Sniper] Failed signed SELL reconciliation deferred order=%s mint=%s reason=%s",
                    order_id, mint, reason,
                )
            else:
                errors += 1
                log.warning(
                    "[Sniper] Failed signed SELL reconciliation failed order=%s mint=%s reason=%s",
                    order_id, mint, reason,
                )
        finally:
            if order_id:
                try:
                    await supabase_request(
                        "POST", "rpc/sniper_live_failed_sell_reconciliation_touch",
                        payload={"p_order_id": order_id},
                    )
                except Exception:
                    pass
    return {
        "checked": checked, "confirmed": confirmed, "applied": applied,
        "closed": closed, "pending": pending, "errors": errors,
    }


async def reconcile_failed_unsigned_sell_orders(
    supabase_request, *, limit=5,
) -> dict:
    """Release active positions only when an unsigned failed SELL has zero balance."""
    rows = await supabase_request(
        "POST", "rpc/sniper_live_failed_unsigned_sell_orders", payload={}
    )
    if not isinstance(rows, list):
        return {"checked": 0, "closed": 0, "pending": 0, "errors": 1}
    checked = closed = pending = errors = 0
    for order in rows[:max(1, min(int(limit), 20))]:
        if not isinstance(order, dict):
            continue
        checked += 1
        order_id = str(order.get("order_id") or "")
        mint = str(order.get("mint") or "")
        position_id = str(order.get("position_id") or "")
        expected_quantity = order.get("expected_quantity")
        try:
            if not order_id or not mint or not position_id or expected_quantity is None:
                pending += 1
                continue
            wallet = await supabase_request(
                "POST", "rpc/sniper_live_order_wallet_get",
                payload={"p_order_id": order_id},
            )
            if (
                not isinstance(wallet, dict)
                or not wallet.get("walletId")
                or not wallet.get("publicKey")
                or wallet.get("orderStatus") != "failed"
                or wallet.get("signature") not in (None, "")
            ):
                pending += 1
                continue
            if await _close_external_zero_balance_position(
                supabase_request, order_id=order_id, position_id=position_id,
                mint=mint, wallet=wallet, expected_quantity=expected_quantity,
                chain_failure_verified=False,
            ):
                closed += 1
        except Exception as exc:
            errors += 1
            log.warning(
                "[Sniper] Failed unsigned SELL zero-balance reconciliation failed order=%s (%s)",
                order_id, type(exc).__name__,
            )
        finally:
            if order_id:
                try:
                    await supabase_request(
                        "POST", "rpc/sniper_live_failed_sell_reconciliation_touch",
                        payload={"p_order_id": order_id},
                    )
                except Exception:
                    pass
    return {"checked": checked, "closed": closed, "pending": pending, "errors": errors}


async def reconcile_historical_external_zero_sales(supabase_request, *, limit=1):
    """Repair one prior zero-balance closure per sweep, never reopen a slot."""
    result={"checked":0,"applied":0,"pending":0,"errors":0}
    try:
        rows=await supabase_request("POST","rpc/sniper_live_historical_external_sale_candidates",payload={})
        if not isinstance(rows,list):
            result["errors"]+=1
            return result
        for candidate in rows[:1]:
            if not isinstance(candidate,dict):
                continue
            position_id=str(candidate.get("position_id") or "")
            result["checked"]+=1
            try:
                expected=Decimal(str(candidate["expected_quantity"]))
                opened_at=datetime.fromisoformat(candidate["opened_at"].replace("Z","+00:00"))
                closed_at=datetime.fromisoformat(candidate["closed_at"].replace("Z","+00:00"))
                if not position_id or not expected.is_finite() or expected<=0 or closed_at<opened_at:
                    result["pending"]+=1
                    continue
                if await _reconcile_full_external_sell_without_owner_index(
                    supabase_request,candidate,expected=expected,opened_at=opened_at,
                    historical_closed_at=closed_at,signature_status_fetcher=fetch_signature_status,
                    transaction_fetcher=fetch_confirmed_transaction,
                ):
                    result["applied"]+=1
                else:
                    result["pending"]+=1
            except Exception as exc:
                result["errors"]+=1
                log.info("[Sniper] Historical external sale deferred (%s)",type(exc).__name__)
            finally:
                if position_id:
                    try:
                        await supabase_request("POST","rpc/sniper_live_historical_external_sale_touch",
                                              payload={"p_position_id":position_id})
                    except Exception:
                        pass
    except Exception as exc:
        result["errors"]+=1
        log.info("[Sniper] Historical external sale audit unavailable (%s)",type(exc).__name__)
    return result


async def _external_wallet_reconciliation_sweep(supabase_request):
    # Bound a slow provider/history lookup without delaying primary order settlement.
    result = {"checked": 0, "applied": 0, "pending": 0, "errors": 0}
    for reconcile, limit, timeout in (
        (reconcile_external_partial_sell_fills, 4, 45),
        (reconcile_external_failed_sell_fills, 3, 30),
        (reconcile_historical_external_zero_sales, 1, 12),
    ):
        try:
            sweep = await asyncio.wait_for(reconcile(supabase_request, limit=limit), timeout=timeout)
            for key in result:
                result[key] += sweep[key]
        except asyncio.TimeoutError:
            result["errors"] += 1
            log.info("[Sniper] External wallet audit timed out (%s)", reconcile.__name__)
    return result


async def live_fill_reconciliation_worker(supabase_request, state):
    external_task = None
    try:
        while True:
            try:
                if not getattr(supabase_request, "db_available", lambda: True)():
                    state["liveFillReconcilerStatus"] = "paused_database_unavailable"
                    await asyncio.sleep(5)
                    continue
                external_result = {"checked": 0, "applied": 0, "pending": 0, "errors": 0}
                if external_task is not None and external_task.done():
                    try:
                        external_result = external_task.result()
                    except Exception as exc:
                        external_result["errors"] = 1
                        log.warning("[Sniper] External wallet audit deferred (%s)", type(exc).__name__)
                    external_task = None
                if external_task is None:
                    external_task = asyncio.create_task(_external_wallet_reconciliation_sweep(supabase_request))
                unknown = await reconcile_unknown_live_orders(supabase_request, limit=2)
                confirmed_result = await reconcile_confirmed_live_orders(supabase_request, limit=2)
                failed_sells = await reconcile_failed_signed_sell_orders(supabase_request, limit=2)
                failed_unsigned_sells = await reconcile_failed_unsigned_sell_orders(supabase_request, limit=2)
                result = {
                    'externalSellChecked': external_result['checked'],
                    'externalSellApplied': external_result['applied'],
                    'externalSellPending': external_result['pending'],
                    'unknownChecked': unknown['checked'], 'unknownConfirmed': unknown['confirmed'],
                    'unknownFailed': unknown['failed'], 'unknownPending': unknown['pending'],
                    'errors': external_result['errors'] + unknown['errors'] + failed_sells['errors'] + failed_unsigned_sells['errors'] + confirmed_result['errors'],
                    'failedSellChecked': failed_sells['checked'], 'failedSellConfirmed': failed_sells['confirmed'],
                    'failedSellFillsApplied': failed_sells['applied'], 'failedSellClosed': failed_sells['closed'],
                    'failedSellPending': failed_sells['pending'],
                    'failedUnsignedSellChecked': failed_unsigned_sells['checked'],
                    'failedUnsignedSellClosed': failed_unsigned_sells['closed'],
                    'failedUnsignedSellPending': failed_unsigned_sells['pending'],
                    'confirmedChecked': confirmed_result['checked'], 'fillsApplied': confirmed_result['applied'],
                    'fillPending': confirmed_result['pending'],
                }
                checked = (result['externalSellChecked'] + result['unknownChecked'] + result['failedSellChecked']
                           + result['failedUnsignedSellChecked'] + result['confirmedChecked'])
                state['liveFillReconcilerStatus'] = 'active' if checked else 'idle'
                state['liveFillReconcilerLastAt'] = int(time.time() * 1000)
                state['liveFillReconcilerLastSweep'] = result
                state['liveFillReconcilerLastError'] = None
                if checked:
                    log.info('[Sniper] Live reconciliation external_sell=%s/%s unknown=%s failed_sell=%s/%s external_zero_closed=%s unsigned_zero_closed=%s confirmed=%s fills=%s pending=%s errors=%s', result['externalSellApplied'], result['externalSellChecked'], result['unknownChecked'], result['failedSellConfirmed'], result['failedSellChecked'], result['failedSellClosed'], result['failedUnsignedSellClosed'], result['confirmedChecked'], result['fillsApplied'] + result['failedSellFillsApplied'], result['externalSellPending'] + result['unknownPending'] + result['failedSellPending'] + result['failedUnsignedSellPending'] + result['fillPending'], result['errors'])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                state['liveFillReconcilerStatus'] = 'error'
                state['liveFillReconcilerLastError'] = type(exc).__name__
                paused = any(marker in str(exc).lower() for marker in ("supabase network backoff active", "supabase timeout backoff active", "supabase temporarily unavailable"))
                if paused:
                    log.debug('[Sniper] Live fill reconciliation paused by shared Supabase circuit breaker')
                else:
                    log.warning('[Sniper] Live fill reconciler failed (%s)', type(exc).__name__)
            await asyncio.sleep(30)
    finally:
        if external_task is not None:
            external_task.cancel()
            await asyncio.gather(external_task, return_exceptions=True)


async def _fail_prepared_order_result(supabase_request, order_id: str, error_code: str) -> dict:
    """Fail only an unclaimed prepared order; never overwrite another worker's broadcast."""
    changed = await supabase_request(
        "POST",
        "rpc/sniper_live_order_fail_if_prepared",
        payload={"p_order_id": order_id, "p_error_code": error_code},
    )
    if changed is True:
        return {"orderId": order_id, "status": "failed", "errorCode": error_code}
    return {
        "orderId": order_id,
        "status": "unknown",
        "errorCode": "order_claimed_by_concurrent_worker",
        "reused": True,
    }


async def submit_live_order(
    *,
    telegram_id: int,
    client_order_id: str,
    mint: str,
    side: str,
    amount: float,
    supabase_request: Callable[..., Awaitable[Any]],
    executor: Callable[..., Awaitable[dict]] = execute_pumpportal_local_trade,
    balance_checker: Callable[..., Awaitable[int]] = get_wallet_sol_balance_lamports,
    transaction_fetcher: Callable[..., Awaitable[dict | None]] = fetch_confirmed_transaction,
    token_balance_checker: Callable[..., Awaitable[dict]] = get_wallet_token_balance,
    priority_fee_sol: float | None = None,
    allow_manual_exit: bool = False,
    pool: str = "auto",
    boost_legacy_client_order_id: str | None = None,
    preflight_simulator: Callable[..., Awaitable[dict]] | None = None,
    preflight_verified: bool = False,
    entry_reference_price_sol=None,
    entry_event_at=None,
    lp_first_status: str | None = None,
    source_attribution: dict | None = None,
    pre_launch_entry: bool = False,
    exit_reason: str | None = None,
) -> dict:
    """Prepare, lock, sign, broadcast and record one idempotent Live order.

    The caller must enforce the higher-level live readiness gate. This function
    additionally requires the global execution flag and marks the database order
    as broadcasting before the network broadcast begins. Any inconclusive result
    remains non-retryable until a separate reconciler resolves it.
    """
    manual_sell_override = bool(allow_manual_exit and side == "sell")
    if not live_execution_enabled() and not manual_sell_override:
        raise LiveExecutionDisabled("live_execution_globally_disabled")
    if not isinstance(telegram_id, int) or isinstance(telegram_id, bool) or telegram_id <= 0:
        raise ValueError("invalid_telegram_id")
    try:
        normalized_order_id = str(uuid.UUID(str(client_order_id)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("invalid_client_order_id") from exc
    if side not in {"buy", "sell"}:
        raise ValueError("invalid_trade_side")
    if side == "buy" and not live_buy_enabled():
        raise LiveExecutionDisabled("live_buys_temporarily_disabled")
    external_prelaunch_protocols = {"BONK", "STONKFUN", "METEORA_DBC"}
    external_prelaunch_buy = (
        side == "buy" and pre_launch_entry and isinstance(source_attribution, dict)
        and str(source_attribution.get("launch_protocol") or "").upper() in external_prelaunch_protocols
    )
    if side == "buy" and pool not in {"auto", "pump", "jupiter", "boost_listing", "zombcash_direct", "shrine"}:
        raise LiveExecutionDisabled("live_buy_route_not_verified")
    if side == "buy" and pool == "shrine" and not external_prelaunch_buy:
        raise LiveExecutionDisabled("shrine_buy_route_prelaunch_only")
    try:
        numeric_amount = float(amount)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid_trade_amount") from exc
    if not math.isfinite(numeric_amount) or numeric_amount <= 0:
        raise ValueError("invalid_trade_amount")
    # Settings and the authoritative Pump curve read are independent. Fetch
    # them concurrently to remove one full network round-trip from the BUY path;
    # all fail-closed checks still run before order preparation.
    dex_buy = side == "buy" and pool == "jupiter" and not pre_launch_entry
    boost_listing_buy = side == "buy" and pool == "boost_listing"
    normalized_boost_legacy_order_id = None
    if boost_legacy_client_order_id is not None:
        if not boost_listing_buy:
            raise LiveExecutionError("invalid_boost_legacy_order_id")
        try:
            normalized_boost_legacy_order_id = str(uuid.UUID(str(boost_legacy_client_order_id)))
        except (TypeError, ValueError, AttributeError) as exc:
            raise LiveExecutionError("invalid_boost_legacy_order_id") from exc
    if boost_listing_buy and normalized_boost_legacy_order_id is None:
        raise LiveExecutionError("boost_listing_retry_identity_required")
    zombcash_direct_buy = side == "buy" and pool == "zombcash_direct"
    pre_launch_usdc_quote = False
    if zombcash_direct_buy and mint != "6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump":
        raise LiveExecutionDisabled("zombcash_direct_mint_mismatch")
    alternate_route_mayhem_status = None
    if boost_listing_buy:
        # Preserve the dedicated Boost/Listing membership authorization, while
        # independently verifying the Pump Mayhem flag on-chain.
        settings, alternate_route_mayhem_status = await asyncio.gather(
            supabase_request(
                "POST", "rpc/sniper_user_settings_get",
                payload={"p_telegram_id": telegram_id},
            ),
            _get_pump_curve_mayhem_status(mint),
        )
        curve_state = None
    elif dex_buy:
        # DEX/Jupiter execution must not bypass the account-level Mayhem
        # exclusion either; keep its existing source authorization unchanged.
        settings, authorized, alternate_route_mayhem_status = await asyncio.gather(
            supabase_request("POST", "rpc/sniper_user_settings_get", payload={"p_telegram_id": telegram_id}),
            supabase_request("POST", "rpc/sniper_live_dex_entry_allowed_v2", payload={
                "p_telegram_id": telegram_id, "p_mint": mint, "p_amount": numeric_amount,
            }),
            _get_pump_curve_mayhem_status(mint),
        )
        if authorized is not True:
            raise LiveExecutionDisabled("dex_entry_not_authorized")
        curve_state = None
    elif side == "buy" and pre_launch_entry:
        if external_prelaunch_buy:
            settings = await supabase_request(
                "POST", "rpc/sniper_user_settings_get",
                payload={"p_telegram_id": telegram_id},
            )
            curve_state = None
        else:
            settings, curve_state = await asyncio.gather(
                supabase_request("POST", "rpc/sniper_user_settings_get",
                                 payload={"p_telegram_id": telegram_id}),
                _get_pump_curve_state(mint, force_refresh=True),
            )
    elif side == "buy" and zombcash_direct_buy:
        settings = await supabase_request(
            "POST", "rpc/sniper_user_settings_get",
            payload={"p_telegram_id": telegram_id},
        )
        curve_state = None
    elif side == "buy":
        settings, curve_state = await asyncio.gather(
            supabase_request(
                "POST",
                "rpc/sniper_user_settings_get",
                payload={"p_telegram_id": telegram_id},
            ),
            _get_pump_curve_state(mint, force_refresh=True),
        )
    else:
        settings = await supabase_request(
            "POST",
            "rpc/sniper_user_settings_get",
            payload={"p_telegram_id": telegram_id},
        )
        curve_state = None
    if not isinstance(settings, dict):
        raise LiveExecutionDisabled("live_user_settings_unavailable")
    if side == "buy" and (settings.get("mode") != "live" or not settings.get("enabled") or not settings.get("live_armed")):
        raise LiveExecutionDisabled("live_trading_not_armed")

    if side == "buy" and not pre_launch_entry and (boost_listing_buy or dex_buy) and settings.get("exclude_mayhem", True):
        if alternate_route_mayhem_status is None:
            raise LiveExecutionDisabled("mayhem_status_unverified")
        if alternate_route_mayhem_status:
            raise LiveExecutionDisabled("mayhem_token_excluded")

    if (dex_buy or boost_listing_buy) and not is_pumpfun_mint(mint) and lp_first_status is None:
        # Safety for direct lifecycle callers outside the candidate engine:
        # one check, rejecting only a positively verified UNLOCKED result.
        lp_status = LP_GUARD.check(mint, enqueue=False)
        if lp_status == LP_UNLOCKED:
            raise LiveExecutionDisabled("live_lp_unlocked")

    # Pre-Launch accepts native-SOL curves and the official Pump USDC quote.
    # USDC curves use one atomic Jupiter SOL -> USDC -> Pump V3 BUY route:
    # this avoids an untracked standalone conversion and leaves no intermediate
    # USDC balance if the token BUY fails. No token-quality gates are added.
    if side == "buy" and pre_launch_entry:
        if external_prelaunch_buy:
            quote_mint = str(source_attribution.get("quote_mint") or "")
            if quote_mint not in {
                "11111111111111111111111111111111",
                "So11111111111111111111111111111111111111112",
            }:
                raise LiveExecutionDisabled("shrine_prelaunch_non_sol_quote_unsupported")
            pool = "shrine"
        else:
            if not isinstance(curve_state, dict) or not isinstance(curve_state.get("complete"), bool):
                raise LiveExecutionDisabled("pump_curve_reserves_unverified")
            if curve_state["complete"]:
                raise LiveExecutionDisabled("pump_curve_already_completed")
            quote_mint = str(curve_state.get("quote_mint") or "")
            sol_quote = quote_mint in {
                "11111111111111111111111111111111",
                "So11111111111111111111111111111111111111112",
            }
            pre_launch_usdc_quote = quote_mint == USDC_MINT
            if not sol_quote and not pre_launch_usdc_quote:
                raise LiveExecutionDisabled("pump_curve_non_sol_quote_unsupported")
            try:
                if int(curve_state.get("real_token_reserves") or 0) <= 0 or int(curve_state.get("real_quote_reserves") or 0) <= 0:
                    raise LiveExecutionDisabled("pump_curve_reserves_unverified")
            except (TypeError, ValueError, OverflowError) as exc:
                raise LiveExecutionDisabled("pump_curve_reserves_unverified") from exc
            pool = "jupiter" if pre_launch_usdc_quote else "pump"

    # Last-mile Pump curve quality gate for ordinary strategies only.
    if side == "buy" and not pre_launch_entry and not dex_buy and not boost_listing_buy and not zombcash_direct_buy:
        if (
            not isinstance(curve_state, dict)
            or not isinstance(curve_state.get("is_mayhem_mode"), bool)
            or not isinstance(curve_state.get("complete"), bool)
        ):
            raise LiveExecutionDisabled("mayhem_status_unverified")
        if settings.get("exclude_mayhem", True) and curve_state["is_mayhem_mode"]:
            raise LiveExecutionDisabled("mayhem_token_excluded")
        if curve_state["complete"]:
            raise LiveExecutionDisabled("pump_curve_already_completed")
        # The BUY executor and reserve limits are SOL-denominated. Unsupported
        # quote curves cannot be sent through the current execution route.
        if curve_state.get("quote_mint") not in {
            "11111111111111111111111111111111",
            "So11111111111111111111111111111111111111112",
        }:
            raise LiveExecutionDisabled("pump_curve_non_sol_quote_unsupported")
        try:
            real_quote_reserves = Decimal(str(curve_state.get("real_quote_reserves")))
            # Keep the buy no larger than 2% of real curve SOL reserves, with
            # a 0.25 SOL floor. This avoids entering curves that cannot support
            # a meaningful exit even when the feed still reports a live launch.
            minimum_real_quote_reserves = max(
                Decimal("250000000"),
                Decimal(str(numeric_amount)) * Decimal("50000000000"),
            )
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise LiveExecutionDisabled("pump_curve_reserves_unverified") from exc
        if (
            not real_quote_reserves.is_finite()
            or real_quote_reserves < minimum_real_quote_reserves
        ):
            raise LiveExecutionDisabled("pump_curve_real_reserves_below_minimum")
        # Do not let the automatic router switch to a migrated, non-exempt
        # pool in the interval between the curve read and transaction build.
        pool = "pump"
    try:
        max_slippage_bps = int(settings.get("max_slippage_bps", 300))
    except (TypeError, ValueError) as exc:
        raise LiveExecutionError("invalid_stored_slippage") from exc
    if not 1 <= max_slippage_bps <= 5000:
        raise LiveExecutionError("invalid_stored_slippage")

    amount_unit = "sol" if side == "buy" else "token"
    if pre_launch_entry and (side != "buy" or dex_buy or boost_listing_buy or zombcash_direct_buy):
        raise LiveExecutionError("invalid_pre_launch_execution_route")
    prepare_rpc = (
        "rpc/sniper_live_pre_launch_order_prepare" if pre_launch_entry else
        ("rpc/sniper_live_zombcash_direct_order_prepare" if zombcash_direct_buy else
         ("rpc/sniper_live_boost_listing_order_prepare_v2" if boost_listing_buy else
          ("rpc/sniper_live_dex_order_prepare" if dex_buy else "rpc/sniper_live_order_prepare")))
    )
    prepare_payload = {
        "p_telegram_id": telegram_id,
        "p_client_order_id": normalized_order_id,
        "p_mint": mint,
        "p_amount": numeric_amount,
    } if pre_launch_entry else {
        "p_telegram_id": telegram_id,
        "p_client_order_id": normalized_order_id,
        "p_mint": mint,
        "p_side": side,
        "p_amount": numeric_amount,
        "p_amount_unit": amount_unit,
    }
    if boost_listing_buy and normalized_boost_legacy_order_id is not None:
        prepare_payload["p_legacy_client_order_id"] = normalized_boost_legacy_order_id
    prepared = await supabase_request("POST", prepare_rpc, payload=prepare_payload)
    if not isinstance(prepared, dict) or not prepared.get("orderId"):
        raise LiveExecutionError("live_order_prepare_unavailable")

    order_id = str(prepared["orderId"])
    if prepared.get("status") != "prepared":
        # A retry of broadcasting/submitted/unknown/terminal orders never signs
        # or broadcasts again. The caller must use the order reconciliation path.
        return {
            "orderId": order_id,
            "status": str(prepared.get("status") or "unknown"),
            "signature": prepared.get("signature"),
            "reused": True,
        }

    if side == "sell" and exit_reason is not None:
        allowed_exit_reasons = {
            "stop", "take_profit", "profit_lock", "take_profit_stage_1",
            "take_profit_stage_2", "trailing_profit_exit", "flash_dump", "vertical_reversal",
            "stagnant", "stagnant_negative_flow", "dex_stagnant", "expired_unknown_sell_recovery",
            "manual", "parked_recovery", "unspecified",
        }
        normalized_exit_reason = str(exit_reason or "unspecified").strip().lower()
        if normalized_exit_reason not in allowed_exit_reasons:
            return await _fail_prepared_order_result(
                supabase_request, order_id, "invalid_live_exit_reason"
            )
        try:
            stored_exit_reason = await supabase_request(
                "POST", "rpc/sniper_live_order_set_exit_reason",
                payload={"p_order_id": order_id, "p_exit_reason": normalized_exit_reason},
            )
            if stored_exit_reason is not True:
                return await _fail_prepared_order_result(
                    supabase_request, order_id, "live_exit_reason_persist_failed"
                )
        except Exception:
            return await _fail_prepared_order_result(
                supabase_request, order_id, "live_exit_reason_persist_failed"
            )

    # Pre-Launch can safely fetch the order-bound managed wallet while its
    # attribution is being persisted. Both are read-only/metadata operations;
    # balance verification and secret retrieval remain strictly ordered later.
    prelaunch_wallet_task = (
        asyncio.create_task(supabase_request(
            "POST", "rpc/sniper_live_order_wallet_get",
            payload={"p_order_id": order_id},
        )) if pre_launch_entry else None
    )
    if side == "buy" and isinstance(source_attribution, dict):
        raw_keys = source_attribution.get("source_keys")
        raw_details = source_attribution.get("source_details")
        source_keys = [str(x)[:96] for x in raw_keys[:32]
                       if isinstance(x, str) and x.strip()] if isinstance(raw_keys, list) else []
        details = raw_details if isinstance(raw_details, dict) else {}
        attribution = {
            "source_keys": source_keys,
            "source_details": {},
            "execution_route": str(source_attribution.get("execution_route") or pool)[:32],
            "requested_pool": str(pool)[:32],
            "source_status": str(source_attribution.get("source_status") or "unattributed")[:48],
            "candidate_feed": str(source_attribution.get("candidate_feed") or "unknown")[:64],
        }
        # Preserve selection strategy independently from the eventual execution provider.
        if source_attribution.get("strategy") in {"first_launch", "dex", "boost_listing", "pump", "pre_launch_entry"}:
            attribution["strategy"] = source_attribution["strategy"]
        # Preserve bounded, explicit Pre-Launch provenance through order -> position.
        if source_attribution.get("strategy") == "pre_launch_entry":
            for key in (
                "strategy", "entry_mode", "event_type", "event_source",
                "creation_signature", "creation_slot", "mint", "bonding_curve",
                "creator", "block0_applicable", "block0_fee_sol", "block0_fee_status",
                "launch_protocol", "launchpad", "quote_mint", "source_platform",
            ):
                value = source_attribution.get(key)
                if value is None or isinstance(value, (str, int, float, bool)):
                    attribution[key] = value
        # Only the production executor guarantees signature reservation before
        # any relay. Persist this contract before claiming broadcasting; an
        # unsigned abandoned order can then expire safely without RPC history.
        if pre_launch_entry and executor is execute_pumpportal_local_trade:
            attribution["buy_reservation_required_v1"] = True
            # The lifecycle just verified this quote, unlike optional feed metadata.
            if not external_prelaunch_buy:
                attribution["quote_mint"] = quote_mint
        # Persist the selector's bounded, non-secret pre-BUY inputs. The SQL
        # setter performs the authoritative per-lane exposure check before signing.
        for key in ("entry_risk_budget", "candidate_snapshot"):
            value = source_attribution.get(key)
            if isinstance(value, dict) and len(json.dumps(value, default=str)) <= 1024:
                attribution[key] = value
        max_payload_bytes = 12 * 1024
        truncated = False
        for source in sorted(details, key=lambda item: str(item)):
            detail = details[source]
            if not isinstance(source, str) or not isinstance(detail, dict):
                truncated = True
                continue
            attribution["source_details"][source[:96]] = detail
            encoded = json.dumps(attribution, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
            if len(encoded) > max_payload_bytes:
                attribution["source_details"].pop(source[:96], None)
                truncated = True
        if truncated:
            attribution["source_details_truncated"] = True
            attribution["source_status"] = "attributed_partial" if source_keys else "partial_unattributed"
        try:
            has_budget = isinstance(attribution.get("entry_risk_budget"), dict)
            stored_attribution = await supabase_request(
                "POST", ("rpc/sniper_live_order_set_source_attribution_v2" if has_budget
                         else "rpc/sniper_live_order_set_source_attribution"),
                payload={"p_order_id": order_id, "p_source_attribution": attribution},
            )
            accepted = (isinstance(stored_attribution, dict) and stored_attribution.get("accepted") is True
                        if has_budget else stored_attribution is True)
            if not accepted:
                if prelaunch_wallet_task is not None:
                    await asyncio.gather(prelaunch_wallet_task, return_exceptions=True)
                code = ("live_profitability_lane_capacity"
                        if (has_budget and isinstance(stored_attribution, dict)
                            and stored_attribution.get("errorCode") == "live_profitability_lane_capacity")
                        else "live_source_attribution_persist_failed")
                return await _fail_prepared_order_result(supabase_request, order_id, code)
        except Exception as exc:
            if prelaunch_wallet_task is not None:
                await asyncio.gather(prelaunch_wallet_task, return_exceptions=True)
            code = ("live_profitability_lane_capacity" if "live_profitability_lane_capacity" in str(exc).lower()
                    else "live_source_attribution_persist_failed")
            return await _fail_prepared_order_result(supabase_request, order_id, code)

    wallet = (
        await prelaunch_wallet_task
        if prelaunch_wallet_task is not None
        else await supabase_request(
            "POST",
            "rpc/sniper_live_order_wallet_get",
            payload={"p_order_id": order_id},
        )
    )
    if (
        not isinstance(wallet, dict)
        or not wallet.get("publicKey")
        or wallet.get("status") != "active"
        or wallet.get("custodyMode") != "managed"
        or (prepared.get("walletId") and wallet.get("walletId") != prepared.get("walletId"))
    ):
        return await _fail_prepared_order_result(supabase_request, order_id, "active_managed_wallet_required")

    if side == "sell":
        # Never ask PumpPortal to sell more than the wallet currently owns.
        # This read uses Helius first and QuickNode as a read-only fallback.
        try:
            if token_balance_checker is get_wallet_token_balance and executor is execute_pumpportal_local_trade:
                # Fresh positive canonical ATA proof avoids the slow indexed
                # owner query in the hot path. Missing ATA is NOT zero proof.
                try:
                    token_balance = await get_positive_canonical_sell_balance(str(wallet["publicKey"]), mint)
                except LiveExecutionError:
                    token_balance = await token_balance_checker(str(wallet["publicKey"]), mint)
            else:
                # Preserve caller-injected checkers and their verification policy.
                try:
                    token_balance = await token_balance_checker(str(wallet["publicKey"]), mint)
                except LiveExecutionError as balance_error:
                    # Any failed owner-wide enumeration/parse response is inconclusive,
                    # not proof of zero holdings. Try the independently verified
                    # canonical ATA read. It provides only a positive lower bound:
                    # safe for capping this SELL, never for zero-balance reconciliation,
                    # parking, burning, or closing a position.
                    log.warning(
                        "Live SELL indexed token balance unavailable; trying canonical ATA lower bound "
                        "mint=%s reason=%s",
                        mint, str(balance_error)[:100],
                    )
                    token_balance = await get_positive_canonical_sell_balance(
                        str(wallet["publicKey"]), mint
                    )
            available = Decimal(str(token_balance.get("amount", "0"))) if isinstance(token_balance, dict) else Decimal("0")
            decimals = int(token_balance.get("decimals", 0)) if isinstance(token_balance, dict) else -1
            if not available.is_finite() or available <= 0 or not 0 <= decimals <= 18:
                raise LiveExecutionError("wallet_token_balance_empty_or_invalid")
            unit = Decimal(1).scaleb(-decimals)
            requested = Decimal(str(numeric_amount))
            requested_units = requested.quantize(unit, rounding=ROUND_DOWN)
            sell_amount = min(requested_units, available).quantize(unit, rounding=ROUND_DOWN)
            if preflight_verified and sell_amount < requested_units:
                # The exact preflight amount no longer fits the balance. Do not
                # send a differently sized transaction under the old simulation.
                return await _fail_prepared_order_result(
                    supabase_request, order_id, "sell_balance_changed_after_preflight")
            if sell_amount <= 0:
                raise LiveExecutionError("wallet_token_balance_below_trade_precision")
            if sell_amount < requested:
                log.warning("Live sell amount capped to wallet token balance mint=%s", mint)
            numeric_amount = float(sell_amount)
        except Exception as exc:
            # Keep the actual, non-secret reason in logs so RPC outages,
            # malformed responses and a verified empty balance are distinguishable.
            reason = str(exc)[:120] if isinstance(exc, LiveExecutionError) else type(exc).__name__
            log.warning(
                "Live SELL balance proof failed order=%s mint=%s reason=%s error_type=%s",
                order_id, mint, reason, type(exc).__name__,
            )
            return await _fail_prepared_order_result(
                supabase_request, order_id,
                "wallet_token_balance_check_failed",
            )

    execution_fee = priority_fee_sol
    if execution_fee is None:
        try:
            execution_fee = float(os.getenv("SNIPER_PRIORITY_FEE_SOL", "0.000001"))
        except (TypeError, ValueError) as exc:
            return await _fail_prepared_order_result(supabase_request, order_id, "invalid_live_fee_configuration")
    try:
        execution_fee = min(float(execution_fee), 0.000001)
    except (TypeError, ValueError):
        return await _fail_prepared_order_result(supabase_request, order_id, "invalid_live_fee_configuration")
    if not math.isfinite(execution_fee) or not 0 <= execution_fee <= 0.000001:
        return await _fail_prepared_order_result(supabase_request, order_id, "invalid_live_fee_configuration")

    if side == "buy":
        # Require at least 0.01 SOL in the wallet before any BUY, while also
        # covering the exact order amount, ATA rent reserve and execution fee.
        # This is BUY-only: SELL keeps its smaller fee floor so positions can
        # still be closed when the wallet is depleted.
        reserve_sol = 0.003
        required_sol = max(0.01, numeric_amount + execution_fee + reserve_sol)
    else:
        # Sells still need native SOL for the network fee and priority fee.
        # Keep this floor small so a depleted wallet can still close positions.
        required_sol = execution_fee + 0.0001

    try:
        balance_lamports = await balance_checker(str(wallet["publicKey"]))
        required_lamports = math.ceil(required_sol * 1_000_000_000)
        if not isinstance(balance_lamports, int) or isinstance(balance_lamports, bool) or balance_lamports < required_lamports:
            return await _fail_prepared_order_result(supabase_request, order_id, "insufficient_wallet_sol_balance")
    except Exception as exc:
        log.warning("Live wallet balance check failed (%s)", type(exc).__name__)
        return await _fail_prepared_order_result(supabase_request, order_id, "solana_balance_lookup_failed")

    # Every production SELL must pass an unsigned simulation before signing.
    # If PumpPortal's automatic route hits Pump 6024, try explicit supported
    # pools; only the exact pool that passed simulation may be broadcast.
    if side == "sell" and preflight_verified:
        # Shrine may resolve a concrete pool address during the unsigned quote
        # probe. Accept only the base58 pool form emitted by that trusted
        # preflight path; arbitrary route strings remain rejected.
        shrine_pool_route = (
            isinstance(pool, str)
            and re.fullmatch(r"shrine:[1-9A-HJ-NP-Za-km-z]{32,44}", pool) is not None
        )
        if pool not in {"auto", "pump", "pump-amm", "raydium", "shrine", "jupiter"} and not shrine_pool_route:
            return await _fail_prepared_order_result(supabase_request, order_id, "invalid_preflight_route")
    elif side == "sell":
        simulator = preflight_simulator
        if simulator is None and executor is execute_pumpportal_local_trade:
            simulator = simulate_pumpportal_sell
        if simulator is not None:
            route_candidates = []
            # After the preferred route, try independent aggregators before
            # repeatedly probing PumpPortal pool variants. Each candidate must
            # still pass its own unsigned simulation before it can be selected.
            for candidate_pool in (pool, "jupiter", "shrine", "auto", "pump", "pump-amm", "raydium"):
                if candidate_pool not in route_candidates:
                    route_candidates.append(candidate_pool)
            selected_pool = None
            saw_overflow_6024 = False
            for candidate_pool in route_candidates:
                try:
                    if candidate_pool == "jupiter":
                        simulation = await simulate_jupiter_sell(
                            public_key=str(wallet["publicKey"]), mint=mint,
                            amount=numeric_amount, max_slippage_bps=max_slippage_bps,
                            priority_fee_sol=float(execution_fee), pool=candidate_pool,
                            verified_token_decimals=(token_balance.get("decimals") if isinstance(token_balance, dict) else None),
                        )
                    elif candidate_pool == "shrine":
                        simulation = await simulate_shrine_sell(
                            public_key=str(wallet["publicKey"]), mint=mint,
                            amount=numeric_amount, max_slippage_bps=max_slippage_bps,
                            priority_fee_sol=float(execution_fee), pool=candidate_pool,
                        )
                    else:
                        simulation = await simulator(
                            public_key=str(wallet["publicKey"]), mint=mint,
                            amount=numeric_amount, max_slippage_bps=max_slippage_bps,
                            priority_fee_sol=float(execution_fee), pool=candidate_pool,
                        )
                except Exception as exc:
                    log.warning("Live SELL preflight inconclusive mint=%s pool=%s error=%s", mint, candidate_pool, type(exc).__name__)
                    continue
                if isinstance(simulation, dict) and simulation.get("ok") is True:
                    selected_pool = candidate_pool
                    break
                detail = str(simulation.get("error") if isinstance(simulation, dict) else "invalid_simulation_response")
                sim_logs = simulation.get("logs", []) if isinstance(simulation, dict) else []
                detail += " " + " ".join(str(item) for item in sim_logs if item is not None)
                if "6024" in detail or "0x1788" in detail.lower():
                    saw_overflow_6024 = True
                log.warning("Live SELL preflight rejected mint=%s pool=%s overflow_6024=%s", mint, candidate_pool, "6024" in detail or "0x1788" in detail.lower())
            if selected_pool is None:
                code = "pump_program_overflow_6024_after_fresh_quote" if saw_overflow_6024 else "live_sell_preflight_failed"
                return await _fail_prepared_order_result(supabase_request, order_id, code)
            pool = selected_pool
            log.info("Live SELL preflight accepted mint=%s pool=%s amount=%s", mint, pool, numeric_amount)

    # First Launch gets one final event-age check after balance/preflight work,
    # immediately before fetching signing material and entering broadcast.
    if side == "buy" and isinstance(source_attribution, dict) and str(
        source_attribution.get("candidate_feed") or ""
    ) == "sniper_first_launch_event_candidates":
        if not _first_launch_event_is_fresh(entry_event_at):
            return await _fail_prepared_order_result(
                supabase_request, order_id, "first_launch_event_stale_before_broadcast"
            )

    # Retrieve the Vault secret only after all balance and (for SELL) route
    # preflight checks pass. Never fetch signing material for a rejected order.
    secret = await supabase_request(
        "POST",
        "rpc/sniper_live_order_wallet_secret",
        payload={"p_order_id": order_id},
    )
    if not isinstance(secret, str) or not secret:
        # Do not mark an order failed if another worker already claimed it.
        return await _fail_prepared_order_result(supabase_request, order_id, "wallet_secret_unavailable")

    # This durable transition is the retry lock. Do not call the executor unless
    # the database has acknowledged that the order entered broadcasting.
    try:
        await _transition(supabase_request, order_id, "broadcasting")
    except Exception:
        secret = None
        raise

    # A different in-flight DB request may have tripped the circuit while
    # the durable claim was being acknowledged. Leave the claim for the
    # reconciler; never sign/broadcast while the database is unavailable.
    if not getattr(supabase_request, "db_available", lambda: True)():
        secret = None
        return {"orderId": order_id, "status": "unknown", "errorCode": "database_unavailable_after_claim"}

    requested_execution_pool = "jupiter" if (boost_listing_buy or pre_launch_usdc_quote) else ("zombcash_direct" if zombcash_direct_buy else pool)
    reserved_buy_signature = None
    buy_reservation_attempted = False
    # The engine supplies the CREATE receipt time, not order creation time.
    # Use a monotonic deadline after computing the remaining event lifetime.
    pre_launch_deadline = None
    if side == "buy" and pre_launch_entry and isinstance(source_attribution, dict):
        received_ms = source_attribution.get("pre_launch_received_at_ms")
        if received_ms is None:
            snapshot = source_attribution.get("candidate_snapshot")
            if isinstance(snapshot, dict):
                try:
                    event_at = datetime.fromisoformat(str(snapshot.get("entry_at")).replace("Z", "+00:00"))
                    if event_at.tzinfo is not None:
                        received_ms = event_at.timestamp() * 1000
                except (TypeError, ValueError, OverflowError):
                    pass
        if isinstance(received_ms, (int, float)) and not isinstance(received_ms, bool) and math.isfinite(received_ms):
            age_ms = int(time.time() * 1000) - received_ms
            if age_ms >= -5000:
                pre_launch_deadline = time.monotonic() + (PRE_LAUNCH_WINDOW_MS - max(0, age_ms)) / 1000.0

    async def reserve_buy_signature(signature, _last_valid_block_height, route):
        nonlocal reserved_buy_signature, buy_reservation_attempted
        if buy_reservation_attempted:
            raise LiveExecutionError("buy_signature_already_reserved")
        if pre_launch_deadline is not None and time.monotonic() >= pre_launch_deadline:
            raise LiveExecutionError("pre_launch_build_deadline_expired")
        buy_reservation_attempted = True
        reserved_buy_signature = signature
        if not getattr(supabase_request, "db_available", lambda: True)():
            raise LiveExecutionError("database_unavailable_before_buy_relay")
        if isinstance(source_attribution, dict):
            if route == "pumpportal" and source_attribution.get("candidate_feed") == "sniper_first_launch_event_candidates":
                route = "first_launch_pumpportal"
            if source_attribution.get("candidate_feed"):
                stored_route = await supabase_request("POST", "rpc/sniper_live_order_set_execution_route",
                    payload={"p_order_id": order_id, "p_execution_route": route})
                if stored_route is not True:
                    raise LiveExecutionError("buy_route_reservation_unacknowledged")
        saved = await _transition(supabase_request, order_id, "submitted", signature=signature)
        if saved.get("status") != "submitted" or saved.get("signature") != signature:
            raise LiveExecutionError("buy_signature_reservation_unacknowledged")
        if not getattr(supabase_request, "db_available", lambda: True)():
            raise LiveExecutionError("database_unavailable_after_buy_reservation")

    selected_executor = (
        execute_shrine_local_trade
        if side == "buy" and requested_execution_pool == "shrine" and executor is execute_pumpportal_local_trade
        else executor
    )
    # Derive the Pre-Launch retry scope from durable strategy attribution too.
    # This prevents a caller flag omission from disabling the unsigned-only
    # PumpPortal HTTP 400 rebuild for a genuine Pre-Launch BUY.
    pre_launch_pumpportal_buy = bool(
        pre_launch_entry
        or (
            side == "buy"
            and isinstance(source_attribution, dict)
            and source_attribution.get("strategy") == "pre_launch_entry"
        )
    )
    try:
        result = await selected_executor(
            public_key=str(wallet["publicKey"]),
            secret_key_base58=secret,
            mint=mint,
            side=side,
            amount=numeric_amount,
            max_slippage_bps=max_slippage_bps,
            priority_fee_sol=float(execution_fee),
            pool=requested_execution_pool,
            **({"entry_reference_price_sol": entry_reference_price_sol} if dex_buy else {}),
            **({"require_reference_price": False} if (boost_listing_buy or zombcash_direct_buy or pre_launch_usdc_quote) else {}),
            **({"required_quote_mint": USDC_MINT} if pre_launch_usdc_quote else {}),
            **({"pre_launch_entry": pre_launch_pumpportal_buy}
               if selected_executor is execute_pumpportal_local_trade else {}),
            **({"pre_launch_deadline": pre_launch_deadline}
               if selected_executor is execute_pumpportal_local_trade and pre_launch_deadline is not None else {}),
            **({"verified_token_decimals": token_balance.get("decimals")}
               if side == "sell" and selected_executor is execute_pumpportal_local_trade
               and isinstance(token_balance, dict) else {}),
            **({"before_broadcast": reserve_buy_signature}
               if side == "buy" and selected_executor in {execute_pumpportal_local_trade, execute_shrine_local_trade} else {}),
        )
    except LiveExecutionDisabled as exc:
        if buy_reservation_attempted:
            return {"orderId": order_id, "signature": reserved_buy_signature,
                    "status": "unknown", "errorCode": "buy_relay_outcome_unverified"}
        code = str(exc)[:100] or "live_execution_disabled"
        log.warning(
            "Live order blocked order_id=%s side=%s mint=%s reason=%s",
            order_id, side, mint, code,
        )
        await _transition(supabase_request, order_id, "failed", error_code=code)
        return {"orderId": order_id, "status": "failed", "errorCode": code}
    except LiveExecutionError as exc:
        if buy_reservation_attempted:
            return {"orderId": order_id, "signature": reserved_buy_signature,
                    "status": "unknown", "errorCode": "buy_relay_outcome_unverified"}
        code = str(exc)[:100] or "live_execution_failed"
        # Include order context in the runtime log while keeping provider messages,
        # signed transaction bytes, wallet secrets and RPC URLs out of this layer.
        log.warning(
            "Live order execution rejected order_id=%s side=%s mint=%s error_code=%s",
            order_id, side, mint, code,
        )
        await _transition(supabase_request, order_id, "failed", error_code=code)
        return {"orderId": order_id, "status": "failed", "errorCode": code}
    except Exception as exc:
        # Once the broadcasting lock is set, an unexpected exception is
        # ambiguous. Preserve the order as unknown; never submit it again.
        log.warning("Live order outcome unknown (%s)", type(exc).__name__)
        try:
            await _transition(
                supabase_request, order_id, "unknown",
                error_code="execution_outcome_unknown",
            )
        except Exception as transition_exc:
            log.error("Could not persist unknown Live order state (%s)", type(transition_exc).__name__)
        return {"orderId": order_id, "status": "unknown", "errorCode": "execution_outcome_unknown"}
    finally:
        # Do not retain the Vault secret in module state or return values.
        secret = None

    if not isinstance(result, dict):
        result = {"status": "unknown", "errorCode": "invalid_execution_result"}
    result_status = str(result.get("status") or "unknown")
    signature = str(result.get("signature") or "") or None
    if buy_reservation_attempted and signature != reserved_buy_signature:
        signature = reserved_buy_signature
        result_status = "unknown"
        result["errorCode"] = "buy_reserved_signature_mismatch"

    # Persist the route that the executor actually used, not the strategy's
    # requested route. The Jupiter executor explicitly tags its successful path;
    # when a Jupiter-designated BUY returns without that tag, the only permitted
    # success path is the explicit pre-broadcast PumpPortal no-route fallback.
    if side == "buy" and isinstance(source_attribution, dict) and not buy_reservation_attempted:
        actual_route = result.get("executionRoute")
        if actual_route not in {"jupiter", "pumpportal_fallback"}:
            if requested_execution_pool in {"jupiter", "zombcash_direct"}:
                actual_route = "pumpportal_fallback"
            elif requested_execution_pool == "shrine":
                actual_route = "shrine"
            elif str(source_attribution.get("candidate_feed") or "") == "sniper_first_launch_event_candidates":
                actual_route = "first_launch_pumpportal"
            else:
                actual_route = "pumpportal"
        try:
            stored_route = await supabase_request(
                "POST", "rpc/sniper_live_order_set_execution_route",
                payload={"p_order_id": order_id, "p_execution_route": actual_route},
            )
            if stored_route is not True:
                log.warning("Live BUY route attribution update rejected order_id=%s route=%s", order_id, actual_route)
        except Exception as exc:
            log.warning("Live BUY route attribution update failed order_id=%s error=%s", order_id, type(exc).__name__)
    slot = result.get("slot") if isinstance(result.get("slot"), int) and not isinstance(result.get("slot"), bool) else None
    error_code = str(result.get("errorCode") or "")[:100] or None

    try:
        if result_status == "confirmed":
            # The ledger requires a submitted state before confirmed.
            if not buy_reservation_attempted:
                await _transition(supabase_request, order_id, "submitted", signature=signature, chain_slot=slot)
            saved = await _transition(supabase_request, order_id, "confirmed", signature=signature, chain_slot=slot)
        elif result_status == "submitted" and buy_reservation_attempted:
            saved = {"status": "submitted", "signature": signature}
        elif result_status in {"failed", "unknown", "submitted"}:
            saved = await _transition(
                supabase_request, order_id, result_status,
                signature=signature, error_code=error_code, chain_slot=slot,
            )
        else:
            saved = await _transition(
                supabase_request, order_id, "unknown",
                signature=signature, error_code="unrecognized_execution_status",
                chain_slot=slot,
            )
    except Exception as exc:
        # A chain result exists but the DB update failed. The broadcasting state
        # blocks retries; a reconciler can recover using the signature.
        log.error("Live order ledger update failed after execution (%s)", type(exc).__name__)
        return {
            "orderId": order_id,
            "status": "unknown",
            "signature": signature,
            "errorCode": "order_ledger_update_failed",
        }

    final_status = str(saved.get("status") or result_status)
    fill_applied = False
    if final_status == "confirmed" and signature:
        try:
            fill_applied = await _apply_confirmed_fill(
                supabase_request, order_id=order_id, telegram_id=telegram_id,
                wallet_id=str(wallet.get("walletId") or ""),
                wallet_public_key=str(wallet["publicKey"]),
                mint=mint, side=side, signature=signature, chain_slot=slot,
                transaction_fetcher=transaction_fetcher,
                entry_reference_price_sol=entry_reference_price_sol,
                creation_slot=(source_attribution or {}).get("creation_slot") if isinstance(source_attribution, dict) else None,
            )
        except Exception as exc:
            log.warning("Confirmed Live fill not yet applied (%s)", type(exc).__name__)
    return {
        "orderId": order_id,
        "status": final_status,
        "signature": saved.get("signature") or signature,
        "chainSlot": saved.get("chainSlot") or slot,
        "errorCode": saved.get("errorCode") or error_code,
        "fillApplied": fill_applied,
        "fillPending": final_status == "confirmed" and not fill_applied,
        "reused": False,
    }


