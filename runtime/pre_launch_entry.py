"""Pre-Launch Entry policy primitives.

This lane deliberately has no token-quality filters. It only classifies the
technical state of a Pump.fun create event, explicitly excludes Mayhem, and enforces the independent
operator switch. Actual execution remains delegated to the existing Live
order lifecycle and its wallet/route/idempotency guards.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import Any


STRATEGY_KEY = "pre_launch_entry"
SETTING_KEY = "pre_launch_entry"

PUMP_PROGRAM_ID = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
SOL_QUOTE_MINTS = frozenset({
    "11111111111111111111111111111111",
    "So11111111111111111111111111111111111111112",
})
_CREATE_DISCRIMINATORS = frozenset(
    sha256(("global:" + name).encode("ascii")).digest()[:8]
    for name in ("create", "create_v2")
)
_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _instruction_discriminator(data: Any) -> bytes:
    """Solana JSON getTransaction returns base58 compiled instruction data."""
    if not isinstance(data, str) or not 1 <= len(data) <= 1700:
        return b""
    number = 0
    for char in data:
        digit = _BASE58.find(char)
        if digit < 0:
            return b""
        number = number * 58 + digit
    zeroes = len(data) - len(data.lstrip("1"))
    return (b"\x00" * zeroes + number.to_bytes((number.bit_length() + 7) // 8, "big"))[:8]


def confirmed_pump_create_curve(transaction: Any, mint: str, signature: str) -> str | None:
    """Prove that THIS confirmed tx actually creates THIS mint on Pump.

    Account membership or a provider's CREATE_POOL label alone is not proof.
    Handle top-level and CPI instructions including v0 loaded addresses.
    Both Pump create variants put mint first and bonding_curve third.
    """
    if not isinstance(transaction, dict):
        return None
    meta = transaction.get("meta")
    tx = transaction.get("transaction")
    if not isinstance(meta, dict) or "err" not in meta or meta["err"] is not None or not isinstance(tx, dict):
        return None
    sigs = tx.get("signatures")
    message = tx.get("message")
    if not isinstance(sigs, list) or not sigs or sigs[0] != signature or not isinstance(message, dict):
        return None
    static = message.get("accountKeys")
    if not isinstance(static, list) or not all(isinstance(k, str) for k in static):
        return None
    keys = list(static)
    loaded = meta.get("loadedAddresses") or {}
    if not isinstance(loaded, dict):
        return None
    for group in ("writable", "readonly"):
        values = loaded.get(group, [])
        if not isinstance(values, list) or not all(isinstance(k, str) for k in values):
            return None
        keys.extend(values)
    instructions = message.get("instructions")
    if not isinstance(instructions, list):
        return None
    all_instructions = list(instructions)
    for group in meta.get("innerInstructions") or []:
        if isinstance(group, dict) and isinstance(group.get("instructions"), list):
            all_instructions.extend(group["instructions"])
    for instruction in all_instructions:
        if not isinstance(instruction, dict):
            continue
        program_index = instruction.get("programIdIndex")
        accounts = instruction.get("accounts")
        if (type(program_index) is not int or not 0 <= program_index < len(keys)
                or keys[program_index] != PUMP_PROGRAM_ID
                or not isinstance(accounts, list) or len(accounts) < 3):
            continue
        mint_index, curve_index = accounts[0], accounts[2]
        if (type(mint_index) is not int or type(curve_index) is not int
                or not 0 <= mint_index < len(keys) or not 0 <= curve_index < len(keys)
                or keys[mint_index] != mint):
            continue
        if _instruction_discriminator(instruction.get("data")) in _CREATE_DISCRIMINATORS:
            return keys[curve_index]
    return None


def pump_curve_block_reason(state: Any, expected_curve: str = "") -> str | None:
    """Shared fail-closed technical gate for early verification and before BUY.

    Mayhem is explicitly excluded for this lane. Preserve the existing
    positive real-quote reserve requirement and ordinary Live risk gates.
    """
    if not isinstance(state, dict) or type(state.get("is_mayhem_mode")) is not bool:
        return "mayhem_status_unverified"
    if state["is_mayhem_mode"]:
        return "mayhem_token_excluded"
    address = state.get("address")
    if not isinstance(address, str) or not address or (expected_curve and address != expected_curve):
        return "pump_curve_address_unverified"
    if type(state.get("complete")) is not bool:
        return "pump_curve_reserves_unverified"
    if state["complete"]:
        return "pump_curve_already_completed"
    if state.get("quote_mint") not in SOL_QUOTE_MINTS:
        return "pump_curve_non_sol_quote_unsupported"
    positive = ("real_token_reserves", "virtual_token_reserves", "virtual_quote_reserves")
    if any(type(state.get(key)) is not int or state[key] <= 0 for key in positive):
        return "pump_curve_reserves_unverified"
    real_quote = state.get("real_quote_reserves")
    if type(real_quote) is not int or real_quote <= 0:
        return "pump_curve_reserves_unverified"
    return None


def pump_curve_execution_ready(state: Any, expected_curve: str = "") -> bool:
    return pump_curve_block_reason(state, expected_curve) is None


@dataclass(frozen=True)
class PreLaunchCreate:
    mint: str
    signature: str
    creation_slot: int
    bonding_curve: str = ""
    creator: str = ""


def pre_launch_enabled(settings: Any) -> bool:
    """Fail closed: missing or malformed setting means OFF."""
    branch = settings.get(SETTING_KEY) if isinstance(settings, dict) else None
    return isinstance(branch, dict) and branch.get("enabled") is True


def parse_pre_launch_create(event: Any) -> PreLaunchCreate | None:
    """Accept only a decoded Pump.fun CREATE event with chain identity."""
    kind = getattr(getattr(event, "type", None), "value", getattr(event, "type", None))
    if kind not in {"PumpFunCreate", "PumpFunCreateV2"}:
        return None
    data = getattr(event, "data", None)
    meta = getattr(data, "metadata", None)
    mint = str(getattr(data, "mint", "") or "").strip()
    signature = str(getattr(meta, "signature", "") or "").strip()
    slot = getattr(meta, "slot", None)
    if (
        not mint
        or not signature
        or not isinstance(slot, int)
        or isinstance(slot, bool)
        or slot <= 0
    ):
        return None
    return PreLaunchCreate(
        mint=mint,
        signature=signature,
        creation_slot=slot,
        bonding_curve=str(getattr(data, "bonding_curve", "") or ""),
        creator=str(getattr(data, "creator", "") or ""),
    )


def technical_execution_ready(*, mint: str, bonding_curve: str, route_ready: bool,
                              quote_fresh: bool, wallet_ready: bool,
                              live_armed: bool, order_state_clear: bool) -> bool:
    """No token-quality tests: only hard technical/execution preconditions."""
    return bool(
        mint
        and bonding_curve
        and route_ready
        and quote_fresh
        and wallet_ready
        and live_armed
        and order_state_clear
    )


def build_source_attribution(create: PreLaunchCreate, *, event_source: str,
                             entry_mode: str = "pre_launch") -> dict:
    return {
        "strategy": STRATEGY_KEY,
        "entry_mode": entry_mode,
        "event_type": "CREATE",
        "event_source": str(event_source or "shredstream"),
        "creation_signature": create.signature,
        "creation_slot": create.creation_slot,
        "mint": create.mint,
        "bonding_curve": create.bonding_curve or None,
        "creator": create.creator or None,
        "block0_applicable": None,
        "block0_fee_sol": None,
        "block0_fee_status": "awaiting_confirmed_transaction",
    }
