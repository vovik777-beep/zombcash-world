"""Pre-Launch Entry policy primitives.

This lane deliberately has no token-quality filters. It only classifies the
technical state of a Pump.fun create event and enforces the independent
operator switch. Actual execution remains delegated to the existing Live
order lifecycle and its wallet/route/idempotency guards.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


STRATEGY_KEY = "pre_launch_entry"
SETTING_KEY = "pre_launch_entry"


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
