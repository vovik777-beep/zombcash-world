"""Fail-closed Solana native-balance history reconciliation helpers.

This module deliberately does not enable trading or mutate database state. The
caller must persist progress through owner-scoped RPCs and must only mark a
wallet complete when the configured RPC provider guarantees archival history.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable


LAMPORTS_PER_SOL = 1_000_000_000
SIGNATURE_PAGE_SIZE = 1000
MAX_SIGNATURE_PAGES = 1000


class ReconciliationIncomplete(RuntimeError):
    """Raised when the provider cannot prove complete transaction coverage."""


@dataclass(frozen=True)
class TransactionDelta:
    signature: str
    slot: int
    delta_lamports: int
    fee_lamports: int
    failed: bool


@dataclass(frozen=True)
class ReconciliationResult:
    baseline_slot: int
    target_slot: int
    baseline_lamports: int
    observed_lamports: int
    calculated_lamports: int
    discrepancy_lamports: int
    transaction_count: int
    last_scanned_slot: int


def _valid_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def wallet_transaction_delta(
    transaction: dict, public_key: str, signature: str, slot: int
) -> TransactionDelta:
    """Extract the wallet's exact native SOL balance delta from transaction meta.

    preBalances/postBalances include transaction fees, including failed
    transactions. Loaded addresses are appended after static message keys as
    specified by the Solana JSON transaction representation.
    """
    if not isinstance(transaction, dict) or not isinstance(transaction.get("meta"), dict):
        raise ReconciliationIncomplete("transaction_metadata_unavailable")
    meta = transaction["meta"]
    pre = meta.get("preBalances")
    post = meta.get("postBalances")
    fee = meta.get("fee")
    if not isinstance(pre, list) or not isinstance(post, list) or not _valid_int(fee) or fee < 0:
        raise ReconciliationIncomplete("transaction_balance_metadata_incomplete")

    tx = transaction.get("transaction")
    message = tx.get("message") if isinstance(tx, dict) else None
    static_keys = message.get("accountKeys") if isinstance(message, dict) else None
    if not isinstance(static_keys, list):
        raise ReconciliationIncomplete("transaction_account_keys_unavailable")

    keys = []
    for key in static_keys:
        value = key.get("pubkey") if isinstance(key, dict) else key
        if not isinstance(value, str):
            raise ReconciliationIncomplete("transaction_account_key_invalid")
        keys.append(value)

    loaded = meta.get("loadedAddresses") or {}
    if not isinstance(loaded, dict):
        raise ReconciliationIncomplete("transaction_loaded_addresses_invalid")
    for group in ("writable", "readonly"):
        values = loaded.get(group) or []
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            raise ReconciliationIncomplete("transaction_loaded_addresses_invalid")
        keys.extend(values)

    if len(pre) != len(keys) or len(post) != len(keys):
        raise ReconciliationIncomplete("transaction_balance_key_count_mismatch")
    try:
        index = keys.index(public_key)
    except ValueError as exc:
        raise ReconciliationIncomplete("wallet_missing_from_transaction_keys") from exc

    before, after = pre[index], post[index]
    if not _valid_int(before) or not _valid_int(after) or before < 0 or after < 0:
        raise ReconciliationIncomplete("transaction_wallet_balance_invalid")
    if not _valid_int(slot) or slot < 0 or not isinstance(signature, str) or not signature:
        raise ReconciliationIncomplete("transaction_identity_invalid")

    # meta.err is intentionally not a reason to discard the delta: failed
    # transactions still debit the fee from the fee payer's native balance.
    return TransactionDelta(
        signature=signature,
        slot=slot,
        delta_lamports=after - before,
        fee_lamports=fee,
        failed=meta.get("err") is not None,
    )


async def scan_wallet_history(
    *,
    rpc: Callable[[str, list], Awaitable[Any]],
    public_key: str,
    baseline_slot: int,
    baseline_lamports: int,
    archival_history_guaranteed: bool,
    page_size: int = SIGNATURE_PAGE_SIZE,
    max_pages: int = MAX_SIGNATURE_PAGES,
) -> ReconciliationResult:
    """Scan all wallet signatures after baseline through one balance context.

    The provider must explicitly be configured as archival. The scan is
    conservative: a missing transaction detail, malformed page, repeated
    cursor, page cap, or missing baseline boundary aborts completion.
    """
    if not archival_history_guaranteed:
        raise ReconciliationIncomplete("archival_history_provider_required")
    if not isinstance(public_key, str) or not public_key:
        raise ReconciliationIncomplete("wallet_public_key_missing")
    if not _valid_int(baseline_slot) or baseline_slot < 0:
        raise ReconciliationIncomplete("baseline_slot_invalid")
    if not _valid_int(baseline_lamports) or baseline_lamports < 0:
        raise ReconciliationIncomplete("baseline_balance_invalid")
    page_size = max(1, min(int(page_size), SIGNATURE_PAGE_SIZE))
    max_pages = max(1, min(int(max_pages), MAX_SIGNATURE_PAGES))

    balance_result = await rpc(
        "getBalance",
        [public_key, {"commitment": "confirmed", "withContext": True}],
    )
    if not isinstance(balance_result, dict):
        raise ReconciliationIncomplete("wallet_balance_context_unavailable")
    context = balance_result.get("context")
    observed = balance_result.get("value")
    target_slot = context.get("slot") if isinstance(context, dict) else None
    if not _valid_int(target_slot) or target_slot < baseline_slot:
        raise ReconciliationIncomplete("wallet_balance_context_invalid")
    if not _valid_int(observed) or observed < 0:
        raise ReconciliationIncomplete("wallet_balance_invalid")

    cursor = None
    seen = set()
    deltas: dict[str, TransactionDelta] = {}
    boundary_reached = False
    last_scanned_slot = baseline_slot

    for _ in range(max_pages):
        options = {"limit": page_size, "commitment": "confirmed"}
        if cursor:
            options["before"] = cursor
        page = await rpc("getSignaturesForAddress", [public_key, options])
        if not isinstance(page, list) or (page and not all(isinstance(row, dict) for row in page)):
            raise ReconciliationIncomplete("signature_history_page_invalid")
        if not page:
            raise ReconciliationIncomplete("baseline_boundary_not_found")

        for row in page:
            signature = row.get("signature")
            slot = row.get("slot")
            if not isinstance(signature, str) or not _valid_int(slot):
                raise ReconciliationIncomplete("signature_history_entry_invalid")
            if signature in seen:
                raise ReconciliationIncomplete("signature_history_cursor_repeated")
            seen.add(signature)
            if slot <= baseline_slot:
                boundary_reached = True
                continue
            if slot > target_slot:
                continue
            tx = await rpc(
                "getTransaction",
                [signature, {
                    "commitment": "confirmed",
                    "encoding": "json",
                    "maxSupportedTransactionVersion": 0,
                }],
            )
            if not isinstance(tx, dict):
                raise ReconciliationIncomplete("transaction_detail_unavailable")
            delta = wallet_transaction_delta(tx, public_key, signature, slot)
            deltas[signature] = delta
            last_scanned_slot = max(last_scanned_slot, slot)

        if boundary_reached:
            break
        next_cursor = page[-1].get("signature")
        if not isinstance(next_cursor, str) or next_cursor == cursor:
            raise ReconciliationIncomplete("signature_history_cursor_invalid")
        cursor = next_cursor
    else:
        raise ReconciliationIncomplete("signature_history_page_limit_reached")

    calculated = baseline_lamports + sum(item.delta_lamports for item in deltas.values())
    discrepancy = observed - calculated
    if discrepancy != 0:
        raise ReconciliationIncomplete("wallet_balance_discrepancy")

    return ReconciliationResult(
        baseline_slot=baseline_slot,
        target_slot=target_slot,
        baseline_lamports=baseline_lamports,
        observed_lamports=observed,
        calculated_lamports=calculated,
        discrepancy_lamports=discrepancy,
        transaction_count=len(deltas),
        last_scanned_slot=last_scanned_slot,
    )
