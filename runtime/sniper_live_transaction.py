"""Strict parsing of confirmed Solana transaction fills for Live accounting."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from functools import lru_cache
from typing import Any


LAMPORTS_PER_SOL = Decimal("1000000000")
WRAPPED_SOL_MINT = "So11111111111111111111111111111111111111112"


PUMP_AMM_PROGRAM_ID = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
PUMP_AMM_SELL_V2_DISCRIMINATOR = bytes.fromhex("5df6823ce7e940b2")
PUMP_BONDING_PROGRAM_ID = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMP_BONDING_SELL_V3_DISCRIMINATOR = bytes.fromhex("1c92de7726c469d5")
# Compatibility for existing diagnostic/tests imports.
PUMP_BONDING_CURVE_PROGRAM_ID = PUMP_BONDING_PROGRAM_ID
PUMP_BONDING_CURVE_SELL_V3_DISCRIMINATOR = PUMP_BONDING_SELL_V3_DISCRIMINATOR
RAYDIUM_CPMM_PROGRAM_ID = "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C"
RAYDIUM_CPMM_SWAP_BASE_INPUT_DISCRIMINATOR = bytes.fromhex("8fbe5adac41e33de")
TOKEN_PROGRAM_IDS = {
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
}
_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _base58_decode(value: Any) -> bytes | None:
    if not isinstance(value, str) or not value:
        return None
    number = 0
    try:
        for char in value:
            number = number * 58 + _BASE58_ALPHABET.index(char)
    except ValueError:
        return None
    raw = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    leading_zeroes = len(value) - len(value.lstrip("1"))
    return (b"\x00" * leading_zeroes) + raw


def _swap_quote_transfer_proven(
    transaction: dict,
    *,
    wallet_public_key: str,
    sold_mint: str,
    quote_mint: str,
    quote_account_indexes: set[int],
    sold_account_indexes: set[int],
    sold_amount: Decimal,
    quote_amount: Decimal,
    quote_decimals: int,
) -> bool:
    """Require the wallet's incoming token delta to be an output of a supported swap.

    The outer instruction must be a recognized Pump AMM V2 SELL, Pump.fun
    bonding-curve sell_v3, or Raydium CPMM swap_base_input. The destination must be a wallet-owned account for the positive quote mint;
    the source must be a pool account passed to the same top-level swap
    instruction. Transfer-fee tokens may credit less than the gross transfer,
    so the gross transfer must cover the exact net wallet balance increase.
    """
    meta = transaction.get("meta")
    tx = transaction.get("transaction")
    message = tx.get("message") if isinstance(tx, dict) else None
    if not isinstance(meta, dict) or not isinstance(message, dict):
        return False
    account_keys = [_account_key(item) for item in (message.get("accountKeys") or [])]
    if any(not key for key in account_keys) or wallet_public_key not in account_keys:
        return False
    loaded = meta.get("loadedAddresses") or {}
    if isinstance(loaded, dict):
        account_keys.extend(
            key for group in ("writable", "readonly")
            for key in (loaded.get(group) or []) if isinstance(key, str)
        )
    instructions = message.get("instructions")
    inner_groups = meta.get("innerInstructions")
    if not isinstance(instructions, list) or not isinstance(inner_groups, list):
        return False
    quote_raw = quote_amount * (Decimal(10) ** quote_decimals)
    if quote_raw != quote_raw.to_integral_value() or quote_raw <= 0:
        return False
    required_raw = int(quote_raw)
    gross_transfer_raw = 0

    def indexed_key(index):
        return account_keys[index] if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(account_keys) else None

    balance_entries = (meta.get("preTokenBalances") or []) + (meta.get("postTokenBalances") or [])

    def matching_entries(index, owner, mint):
        return [entry for entry in balance_entries if isinstance(entry, dict)
                and entry.get("accountIndex") == index and entry.get("owner") == owner and entry.get("mint") == mint]

    for group in inner_groups:
        if not isinstance(group, dict):
            continue
        outer_index = group.get("index")
        if not isinstance(outer_index, int) or isinstance(outer_index, bool) or not 0 <= outer_index < len(instructions):
            continue
        outer = instructions[outer_index]
        if not isinstance(outer, dict):
            continue
        outer_program = indexed_key(outer.get("programIdIndex"))
        outer_data = _base58_decode(outer.get("data"))
        bonding_v3 = (outer_program == PUMP_BONDING_PROGRAM_ID and outer_data is not None
                      and outer_data.startswith(PUMP_BONDING_SELL_V3_DISCRIMINATOR))
        supported_swap = bonding_v3 or (
            outer_program == PUMP_AMM_PROGRAM_ID
            and outer_data is not None
            and outer_data.startswith(PUMP_AMM_SELL_V2_DISCRIMINATOR)
        ) or (
            outer_program == RAYDIUM_CPMM_PROGRAM_ID
            and outer_data is not None
            and outer_data.startswith(RAYDIUM_CPMM_SWAP_BASE_INPUT_DISCRIMINATOR)
        )
        if not supported_swap:
            continue
        ordered_accounts = outer.get("accounts") or []
        if not isinstance(ordered_accounts, list):
            continue
        outer_accounts = {
            item for item in ordered_accounts
            if isinstance(item, int) and not isinstance(item, bool)
        }
        outer_mints = {indexed_key(index) for index in outer_accounts}
        if not outer_accounts or sold_mint not in outer_mints or quote_mint not in outer_mints:
            continue
        # The bonding curve uses a different account layout from Pump AMM.
        # Bind both legs to the exact curve vaults and wallet-owned accounts.
        if bonding_v3:
            if len(ordered_accounts) < 11:
                continue
            base_mint_i, quote_mint_i, sold_program_i, quote_program_i, curve_i, base_vault_i, quote_vault_i, user_i, user_base_i, user_quote_i = ordered_accounts[1:11]
            curve = indexed_key(curve_i)
            if (
                indexed_key(base_mint_i) != sold_mint or indexed_key(quote_mint_i) != quote_mint
                or indexed_key(user_i) != wallet_public_key or not curve or curve == wallet_public_key
                or indexed_key(sold_program_i) not in TOKEN_PROGRAM_IDS
                or indexed_key(quote_program_i) not in TOKEN_PROGRAM_IDS
                or user_base_i not in sold_account_indexes or user_quote_i not in quote_account_indexes
                or not matching_entries(base_vault_i, curve, sold_mint)
                or not matching_entries(quote_vault_i, curve, quote_mint)
                or not matching_entries(user_quote_i, wallet_public_key, quote_mint)
            ):
                continue
            sold_decimals = {entry.get("uiTokenAmount", {}).get("decimals")
                             for entry in matching_entries(user_base_i, wallet_public_key, sold_mint)}
            if len(sold_decimals) != 1:
                continue
            sold_dec = next(iter(sold_decimals))
            if not isinstance(sold_dec, int) or isinstance(sold_dec, bool) or not 0 <= sold_dec <= 18:
                continue
            sold_raw = sold_amount * (Decimal(10) ** sold_dec)
            if sold_raw != sold_raw.to_integral_value() or sold_raw <= 0:
                continue
            bonding_sold_raw = bonding_quote_raw = 0
        for inner in group.get("instructions") or []:
            if not isinstance(inner, dict) or indexed_key(inner.get("programIdIndex")) not in TOKEN_PROGRAM_IDS:
                continue
            inner_program = indexed_key(inner.get("programIdIndex"))
            accounts = inner.get("accounts")
            data = _base58_decode(inner.get("data"))
            if not isinstance(accounts, list) or data is None or not data:
                continue
            opcode = data[0]
            source_index = destination_index = None
            mint_account_index = None
            instruction_mint = None
            amount_offset = 1
            decimals_offset = None
            if opcode == 3 and len(data) >= 9 and len(accounts) >= 3:
                source_index, destination_index = accounts[0], accounts[1]
            elif opcode == 12 and len(data) >= 10 and len(accounts) >= 4:
                source_index, mint_index, destination_index = accounts[0], accounts[1], accounts[2]
                mint_account_index = mint_index
                instruction_mint = indexed_key(mint_index)
                amount_offset, decimals_offset = 1, 9
            elif opcode == 26 and len(data) >= 19 and data[1] == 1 and len(accounts) >= 4:
                source_index, mint_index, destination_index = accounts[0], accounts[1], accounts[2]
                mint_account_index = mint_index
                instruction_mint = indexed_key(mint_index)
                amount_offset, decimals_offset = 2, 10
            else:
                continue
            if (
                not isinstance(source_index, int) or isinstance(source_index, bool)
                or not isinstance(destination_index, int) or isinstance(destination_index, bool)
                or indexed_key(source_index) is None or indexed_key(destination_index) is None
                or source_index not in outer_accounts or destination_index not in outer_accounts
                or (mint_account_index is not None and mint_account_index not in outer_accounts)
            ):
                continue
            amount_end = amount_offset + 8
            if len(data) < amount_end:
                continue
            transfer_amount = int.from_bytes(data[amount_offset:amount_end], "little")
            if transfer_amount <= 0:
                continue
            if bonding_v3:
                # Checked transfers prove their mint and precision directly; an
                # unchecked transfer must still match the verified vault pair.
                if (source_index == user_base_i and destination_index == base_vault_i
                    and inner_program == indexed_key(sold_program_i)
                    and (instruction_mint is None or instruction_mint == sold_mint)
                    and (decimals_offset is None or (len(data) > decimals_offset and data[decimals_offset] == sold_dec))):
                    bonding_sold_raw += transfer_amount
                elif (source_index == quote_vault_i and destination_index == user_quote_i
                      and inner_program == indexed_key(quote_program_i)
                      and (instruction_mint is None or instruction_mint == quote_mint)
                      and (decimals_offset is None or (len(data) > decimals_offset and data[decimals_offset] == quote_decimals))):
                    bonding_quote_raw += transfer_amount
                continue
            if (destination_index not in quote_account_indexes or source_index in quote_account_indexes
                or (instruction_mint is not None and instruction_mint != quote_mint)):
                continue
            if decimals_offset is not None and (len(data) <= decimals_offset or data[decimals_offset] != quote_decimals):
                continue
            gross_transfer_raw += transfer_amount
        if bonding_v3 and bonding_sold_raw == sold_raw and bonding_quote_raw >= required_raw:
            return True
    return gross_transfer_raw >= required_raw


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


@lru_cache(maxsize=32)
def _pump_user_volume_accumulator_address(wallet_public_key: str) -> str | None:
    """Derive this wallet's Pump.fun user volume accumulator PDA."""
    try:
        from solders.pubkey import Pubkey

        wallet = Pubkey.from_string(wallet_public_key)
        program = Pubkey.from_string(PUMP_BONDING_PROGRAM_ID)
        address, _ = Pubkey.find_program_address(
            [b"user_volume_accumulator", bytes(wallet)],
            program,
        )
        return str(address)
    except (ImportError, TypeError, ValueError):
        return None


def _pump_pda_rent_state(
    account_keys: list[str],
    pre_balances: list[int],
    post_balances: list[int],
    wallet_public_key: str,
) -> dict | None:
    """Return exact PDA rent delta and remaining lock from transaction metadata.

    Positive delta means rent was locked; negative delta means rent was returned.
    If the PDA is absent from the transaction, its current locked amount is
    unknown rather than assumed to be zero.
    """
    address = _pump_user_volume_accumulator_address(wallet_public_key)
    if address is None:
        return {"address": None, "delta_lamports": 0, "locked_lamports": None}
    index = None
    for candidate_index, key in enumerate(account_keys):
        if key == address:
            if index is not None:
                return None
            index = candidate_index
    if index is None:
        return {"address": address, "delta_lamports": 0, "locked_lamports": None}
    if index >= len(pre_balances) or index >= len(post_balances):
        return None
    before, after = pre_balances[index], post_balances[index]
    if (
        not isinstance(before, int) or isinstance(before, bool) or before < 0
        or not isinstance(after, int) or isinstance(after, bool) or after < 0
    ):
        return None
    return {
        "address": address,
        "delta_lamports": after - before,
        "locked_lamports": after,
    }


def extract_live_fill(transaction: Any, *, wallet_public_key: str, mint: str, side: str, creation_slot: int | None = None) -> dict | None:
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
    pump_pda_rent = _pump_pda_rent_state(
        account_keys, pre_balances, post_balances, wallet_public_key,
    )
    if pump_pda_rent is None:
        return None
    # The PDA is a rent-exempt wallet asset, not swap spend or proceeds.
    # Remove only its observed lamport delta: deposits are not BUY cost, and
    # rent returned on close is not SELL proceeds. An unchanged PDA remains
    # visible as locked rent without changing this fill.
    # Native SOL proceeds/spend are reflected in the wallet delta. When a swap
    # settles in wrapped SOL instead, the wallet delta can contain only the
    # network fee while the quote movement lives in the WSOL token balance.
    # Prefer the native-SOL calculation when it has the expected direction;
    # fall back to the confirmed WSOL token delta only when native SOL does not.
    trade_delta_lamports = (
        wallet_delta + token_accounts_lamport_delta + fee_lamports
        + pump_pda_rent["delta_lamports"]
    )
    if side == "buy" and trade_delta_lamports >= 0 and wsol_token_delta_lamports < 0:
        trade_delta_lamports = wsol_token_delta_lamports
    elif side == "sell" and trade_delta_lamports <= 0 and wsol_token_delta_lamports > 0:
        trade_delta_lamports = wsol_token_delta_lamports
    if side == "buy" and trade_delta_lamports >= 0:
        return None
    if side == "sell" and trade_delta_lamports <= 0:
        # A non-SOL quote is accepted only when the exact incoming wallet token
        # account is funded by a transfer nested under the same recognized swap
        # instruction (Pump AMM V2 SELL, Pump.fun bonding sell_v3, or Raydium CPMM).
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
                quote_delta = after - before
                _, quote_account_indexes, _ = owned_amounts(post_entries, other_mint)
                if not _swap_quote_transfer_proven(
                    transaction,
                    wallet_public_key=wallet_public_key,
                    sold_mint=mint,
                    quote_mint=other_mint,
                    quote_account_indexes=quote_account_indexes,
                    sold_account_indexes=token_account_indexes,
                    sold_amount=filled_tokens,
                    quote_amount=quote_delta,
                    quote_decimals=quote_decimals_value,
                ):
                    return None
                positive_quotes.append((other_mint, quote_delta, quote_decimals_value))
        if len(positive_quotes) > 1:
            return None
        if positive_quotes:
            quote_mint, quote_amount_value, quote_decimals = positive_quotes[0]
            quote_amount = str(quote_amount_value)
        trade_delta_lamports = 0

    filled_sol = Decimal(max(0, abs(trade_delta_lamports))) / LAMPORTS_PER_SOL
    price_sol = filled_sol / filled_tokens if filled_sol > 0 else Decimal("0")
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

    transaction_slot = slot if isinstance(slot, int) and not isinstance(slot, bool) else None
    block0_applicable = (
        isinstance(creation_slot, int) and not isinstance(creation_slot, bool)
        and creation_slot >= 0 and transaction_slot == creation_slot
    )

    return {
        "mint": mint,
        "side": side,
        "creationSlot": creation_slot if isinstance(creation_slot, int) and not isinstance(creation_slot, bool) and creation_slot >= 0 else None,
        "block0Applicable": block0_applicable,
        # The exact Block0 transfer is a protocol-fee component collected in the
        # paired asset. Do not estimate it from a published percentage: Pump can
        # change the on-chain rate and routed legs can collect it elsewhere.
        "block0FeeSol": None,
        "block0FeeStatus": "included_in_confirmed_trade_cost_not_separately_decoded" if block0_applicable else ("not_applicable" if creation_slot is not None else "creation_slot_unknown"),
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
        "pumpPdaAddress": pump_pda_rent["address"],
        "pumpPdaRentDeltaLamports": pump_pda_rent["delta_lamports"],
        "pumpPdaRentDeltaSol": str(Decimal(pump_pda_rent["delta_lamports"]) / LAMPORTS_PER_SOL),
        "pumpPdaRentLockedLamports": pump_pda_rent["locked_lamports"],
        "slot": slot,
        "blockTime": block_time,
    }
