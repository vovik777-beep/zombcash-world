"""Strict parsing of confirmed Solana transaction fills for Live accounting."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any


LAMPORTS_PER_SOL = Decimal("1000000000")
WRAPPED_SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
STABLECOIN_MINTS = {USDC_MINT, USDT_MINT}


def _account_key(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        key = value.get("pubkey")
        return key if isinstance(key, str) else None
    return None


def _token_amount(entry: dict) -> Decimal | None:
    ui = entry.get("uiTokenAmount")
    if not isinstance(ui, dict):
        return None
    raw = ui.get("uiAmountString")
    if raw not in (None, ""):
        try:
            value = Decimal(str(raw))
        except InvalidOperation:
            return None
    else:
        raw_amount = ui.get("amount")
        decimals = ui.get("decimals")
        if raw_amount is None or not isinstance(decimals, int) or isinstance(decimals, bool) or not 0 <= decimals <= 18:
            return None
        try:
            value = Decimal(str(raw_amount)) / (Decimal(10) ** decimals)
        except (InvalidOperation, ValueError):
            return None
    return value if value.is_finite() and value >= 0 else None


def extract_live_fill(transaction: Any, *, wallet_public_key: str, mint: str, side: str) -> dict | None:
    """Extract a wallet-owned token delta and SOL trade delta from a confirmed tx.

    The wallet's native SOL delta is adjusted for the transaction fee and the
    lamport delta of the traded token accounts (ATA rent creation/closure).
    This is intentionally fail-closed when owner or account-index evidence is
    missing; callers must not synthesize a fill from an estimated market price.
    """
    if side not in {"buy", "sell"} or not wallet_public_key or not mint:
        return None
    if not isinstance(transaction, dict):
        return None
    meta = transaction.get("meta")
    tx = transaction.get("transaction")
    if not isinstance(meta, dict) or meta.get("err") is not None or not isinstance(tx, dict):
        return None
    message = tx.get("message")
    if not isinstance(message, dict):
        return None

    account_keys = [_account_key(item) for item in (message.get("accountKeys") or [])]
    if any(not key for key in account_keys):
        return None
    loaded = meta.get("loadedAddresses") or {}
    if isinstance(loaded, dict):
        account_keys.extend([key for key in loaded.get("writable") or [] if isinstance(key, str)])
        account_keys.extend([key for key in loaded.get("readonly") or [] if isinstance(key, str)])
    try:
        wallet_index = account_keys.index(wallet_public_key)
    except ValueError:
        return None

    pre_balances = meta.get("preBalances")
    post_balances = meta.get("postBalances")
    fee_lamports = meta.get("fee")
    if (
        not isinstance(pre_balances, list)
        or not isinstance(post_balances, list)
        or wallet_index >= len(pre_balances)
        or wallet_index >= len(post_balances)
        or not isinstance(fee_lamports, int)
        or isinstance(fee_lamports, bool)
        or fee_lamports < 0
    ):
        return None
    if any(not isinstance(value, int) or isinstance(value, bool) or value < 0 for value in pre_balances + post_balances):
        return None

    pre_entries = meta.get("preTokenBalances") or []
    post_entries = meta.get("postTokenBalances") or []
    if not isinstance(pre_entries, list) or not isinstance(post_entries, list):
        return None

    def owned_amounts(entries, target_mint):
        total = Decimal(0)
        indexes = set()
        found_owner_entry = False
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("mint") != target_mint:
                continue
            if entry.get("owner") != wallet_public_key:
                continue
            found_owner_entry = True
            amount = _token_amount(entry)
            index = entry.get("accountIndex")
            if amount is None or not isinstance(index, int) or isinstance(index, bool) or index < 0:
                return None, set(), False
            total += amount
            indexes.add(index)
        return total, indexes, found_owner_entry

    pre_tokens, pre_indexes, pre_found = owned_amounts(pre_entries, mint)
    post_tokens, post_indexes, post_found = owned_amounts(post_entries, mint)
    if pre_tokens is None or post_tokens is None or not (pre_found or post_found):
        return None
    pre_wsol, pre_wsol_indexes, _ = owned_amounts(pre_entries, WRAPPED_SOL_MINT)
    post_wsol, post_wsol_indexes, _ = owned_amounts(post_entries, WRAPPED_SOL_MINT)
    if pre_wsol is None or post_wsol is None:
        return None

    token_delta = post_tokens - pre_tokens
    if side == "buy" and token_delta <= 0:
        return None
    if side == "sell" and token_delta >= 0:
        return None
    filled_tokens = abs(token_delta)
    quote_mint = None
    quote_amount = None
    quote_decimals = None

    token_account_indexes = pre_indexes | post_indexes
    token_accounts_lamport_delta = 0
    for index in token_account_indexes:
        if index >= len(pre_balances) or index >= len(post_balances):
            return None
        token_accounts_lamport_delta += post_balances[index] - pre_balances[index]

    # Wrapped SOL accounts contain both rent-exempt lamports and the wrapped
    # SOL amount. Add only the rent delta; the token amount is part of the trade.
    wsol_indexes = pre_wsol_indexes | post_wsol_indexes
    wsol_lamport_delta = 0
    for index in wsol_indexes:
        if index >= len(pre_balances) or index >= len(post_balances):
            return None
        wsol_lamport_delta += post_balances[index] - pre_balances[index]
    wsol_token_delta_lamports = int((post_wsol - pre_wsol) * LAMPORTS_PER_SOL)
    token_accounts_lamport_delta += wsol_lamport_delta - wsol_token_delta_lamports

    wallet_delta = post_balances[wallet_index] - pre_balances[wallet_index]
    # Native SOL proceeds/spend are reflected in the wallet delta. When a swap
    # settles in wrapped SOL instead, the wallet delta can contain only the
    # network fee while the quote movement lives in the WSOL token balance.
    # Prefer the native-SOL calculation when it has the expected direction;
    # fall back to the confirmed WSOL token delta only when native SOL does not.
    trade_delta_lamports = wallet_delta + token_accounts_lamport_delta + fee_lamports
    if side == "buy" and trade_delta_lamports >= 0 and wsol_token_delta_lamports < 0:
        trade_delta_lamports = wsol_token_delta_lamports
    elif side == "sell" and trade_delta_lamports <= 0 and wsol_token_delta_lamports > 0:
        trade_delta_lamports = wsol_token_delta_lamports
    if side == "buy" and trade_delta_lamports >= 0:
        return None
    if side == "sell" and trade_delta_lamports <= 0:
        # Stablecoin proceeds are recorded separately from SOL-denominated PnL.
        # Only accept one recognized stablecoin increase; arbitrary token
        # increases remain ambiguous and must not be mistaken for SELL proceeds.
        other_mints = {
            entry.get("mint")
            for entry in pre_entries + post_entries
            if isinstance(entry, dict)
            and entry.get("owner") == wallet_public_key
            and entry.get("mint") not in {mint, WRAPPED_SOL_MINT}
        }
        positive_quotes = []
        for other_mint in other_mints:
            if not isinstance(other_mint, str):
                continue
            before, _, _ = owned_amounts(pre_entries, other_mint)
            after, _, _ = owned_amounts(post_entries, other_mint)
            if before is None or after is None:
                return None
            if after > before:
                if other_mint not in STABLECOIN_MINTS:
                    return None
                decimals = {
                    entry.get("uiTokenAmount", {}).get("decimals")
                    for entry in pre_entries + post_entries
                    if isinstance(entry, dict)
                    and entry.get("mint") == other_mint
                    and entry.get("owner") == wallet_public_key
                    and isinstance(entry.get("uiTokenAmount"), dict)
                }
                decimals.discard(None)
                if len(decimals) != 1:
                    return None
                quote_decimals_value = next(iter(decimals))
                if not isinstance(quote_decimals_value, int) or isinstance(quote_decimals_value, bool) or not 0 <= quote_decimals_value <= 18:
                    return None
                positive_quotes.append((other_mint, after - before, quote_decimals_value))
        if len(positive_quotes) > 1:
            return None
        if positive_quotes:
            quote_mint, quote_amount_value, quote_decimals = positive_quotes[0]
            quote_amount = str(quote_amount_value)
        trade_delta_lamports = 0

    filled_sol = Decimal(max(0, abs(trade_delta_lamports))) / LAMPORTS_PER_SOL
    price_sol = filled_sol / filled_tokens
    if (
        not filled_sol.is_finite() or not price_sol.is_finite()
        or (side == "buy" and (filled_sol <= 0 or price_sol <= 0))
        or (side == "sell" and (filled_sol < 0 or price_sol < 0))
    ):
        return None

    slot = transaction.get("slot")
    block_time = transaction.get("blockTime")
    if slot is not None and (not isinstance(slot, int) or isinstance(slot, bool) or slot < 0):
        slot = None
    if block_time is not None and (not isinstance(block_time, int) or isinstance(block_time, bool) or block_time < 0):
        block_time = None

    return {
        "mint": mint,
        "side": side,
        "tokenAmount": str(filled_tokens),
        "solAmount": str(filled_sol),
        "priceSol": str(price_sol),
        "quoteMint": quote_mint,
        "quoteAmount": quote_amount,
        "quoteDecimals": quote_decimals,
        "feeSol": str(Decimal(fee_lamports) / LAMPORTS_PER_SOL),
        "feeLamports": fee_lamports,
        "walletNetLamports": wallet_delta,
        "tokenAccountLamportsDelta": token_accounts_lamport_delta,
        "slot": slot,
        "blockTime": block_time,
    }
