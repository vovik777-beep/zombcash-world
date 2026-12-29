"""Pre-Launch Entry policy primitives.

This lane deliberately has no token-quality filters. It only classifies the
technical state of a Pump.fun create event and enforces the independent
operator switch. Actual execution remains delegated to the existing Live
order lifecycle and its wallet/route/idempotency guards.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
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

def build_live_candidate_attribution(base: Any, *, mint: str, signature: str,
                                     creation_slot: int, received_at_ms: int | None) -> dict:
    """Attach explicit Pre-Launch source provenance to the eventual Live BUY."""
    source = str((base or {}).get("event_source") or "").strip().lower() if isinstance(base, dict) else ""
    known_sources = {"pumpdev", "pumpportal", "shredstream", "pumpdata"}
    source_key = f"pre_launch:{source}" if source in known_sources else None
    observed_at = None
    if isinstance(received_at_ms, (int, float)) and received_at_ms > 0:
        observed_at = datetime.fromtimestamp(received_at_ms / 1000.0, tz=timezone.utc).isoformat()
    source_details = {}
    if source_key and observed_at:
        source_details[source_key] = {
            "observed_at": observed_at,
            "event_source": source,
            "creation_signature": str(signature or ""),
            "creation_slot": int(creation_slot),
        }
    return {
        **(base if isinstance(base, dict) else {}),
        "strategy": STRATEGY_KEY,
        "entry_mode": "pre_launch",
        "event_type": "CREATE",
        "event_source": source or "unknown",
        "creation_signature": str(signature or ""),
        "creation_slot": int(creation_slot),
        "mint": str(mint or ""),
        "candidate_feed": "sniper_pre_launch_ready_targets",
        "source_keys": [source_key] if source_key and observed_at else [],
        "source_details": source_details,
        "source_status": "attributed" if source_key and observed_at else "unattributed",
        "block0_applicable": None,
        "block0_fee_sol": None,
        "block0_fee_status": "awaiting_confirmed_transaction",
    }

