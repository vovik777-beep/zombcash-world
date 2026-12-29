"""Pre-Launch Entry policy primitives.

This lane owns its market-flow quality gate. Execution remains delegated to
the canonical Live order lifecycle; no exit or other-strategy policy lives here.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from typing import Any


STRATEGY_KEY = "pre_launch_entry"
SETTING_KEY = "pre_launch_entry"
MIN_INDEPENDENT_BUYERS_5S = 3
MIN_INDEPENDENT_BUY_SOL_3S = 1.0
MIN_INDEPENDENT_BUY_SOL_5S = 1.5
MAX_TOP_WALLET_SHARE = 0.40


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
    if not mint or not signature or not isinstance(slot, int) or isinstance(slot, bool) or slot <= 0:
        return None
    return PreLaunchCreate(
        mint=mint, signature=signature, creation_slot=slot,
        bonding_curve=str(getattr(data, "bonding_curve", "") or ""),
        creator=str(getattr(data, "creator", "") or ""),
    )


def technical_execution_ready(*, mint: str, bonding_curve: str, route_ready: bool,
                              quote_fresh: bool, wallet_ready: bool,
                              live_armed: bool, order_state_clear: bool) -> bool:
    """Hard technical/execution preconditions, independent of market quality."""
    return bool(mint and bonding_curve and route_ready and quote_fresh
                and wallet_ready and live_armed and order_state_clear)


def _finite_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def pre_launch_market_flow_allowed(row: Any) -> bool:
    """Fail closed unless the fresh SQL market-flow snapshot meets Pre-Launch floors."""
    if not isinstance(row, dict):
        return False
    try:
        buyers = int(row.get("independent_buyers_5s"))
    except (TypeError, ValueError, OverflowError):
        return False
    buy_3s = _finite_number(row.get("independent_buy_sol_3s"))
    buy_5s = _finite_number(row.get("independent_buy_sol_5s"))
    sell_5s = _finite_number(row.get("sell_sol_5s"))
    top_share = _finite_number(row.get("top_wallet_share"))
    return bool(
        buyers >= MIN_INDEPENDENT_BUYERS_5S
        and buy_3s is not None and buy_3s >= MIN_INDEPENDENT_BUY_SOL_3S
        and buy_5s is not None and buy_5s >= MIN_INDEPENDENT_BUY_SOL_5S
        and sell_5s is not None and buy_5s > sell_5s
        and top_share is not None and 0 <= top_share <= MAX_TOP_WALLET_SHARE
    )


def build_pre_launch_market_snapshot(row: dict, *, captured_at: datetime | None = None) -> dict:
    """Return a JSON-safe, auditable record of the exact entry quality evidence."""
    if not pre_launch_market_flow_allowed(row):
        raise ValueError("pre_launch_market_flow_not_qualified")
    stamp = captured_at or datetime.now(timezone.utc)
    return {
        "captured_at": stamp.astimezone(timezone.utc).isoformat(),
        "independent_buyers_5s": int(row["independent_buyers_5s"]),
        "independent_buy_sol_3s": _finite_number(row["independent_buy_sol_3s"]),
        "independent_buy_sol_5s": _finite_number(row["independent_buy_sol_5s"]),
        "sell_sol_5s": _finite_number(row["sell_sol_5s"]),
        "top_wallet_share": _finite_number(row["top_wallet_share"]),
        "minimum_buyers_5s": MIN_INDEPENDENT_BUYERS_5S,
        "minimum_buy_sol_3s": MIN_INDEPENDENT_BUY_SOL_3S,
        "minimum_buy_sol_5s": MIN_INDEPENDENT_BUY_SOL_5S,
        "maximum_top_wallet_share": MAX_TOP_WALLET_SHARE,
    }


def build_source_attribution(create: PreLaunchCreate, *, event_source: str,
                             entry_mode: str = "pre_launch") -> dict:
    return {
        "strategy": STRATEGY_KEY, "entry_mode": entry_mode, "event_type": "CREATE",
        "event_source": str(event_source or "shredstream"),
        "creation_signature": create.signature, "creation_slot": create.creation_slot,
        "mint": create.mint, "bonding_curve": create.bonding_curve or None,
        "creator": create.creator or None, "block0_applicable": None,
        "block0_fee_sol": None, "block0_fee_status": "awaiting_confirmed_transaction",
    }


def build_live_candidate_attribution(base: Any, *, mint: str, signature: str,
                                     creation_slot: int, received_at_ms: int | None) -> dict:
    """Attach explicit Pre-Launch source provenance to the eventual Live BUY."""
    source = str((base or {}).get("event_source") or "").strip().lower() if isinstance(base, dict) else ""
    known_sources = {"pumpdev", "pumpportal", "shredstream"}
    source_key = f"pre_launch:{source}" if source in known_sources else None
    observed_at = None
    if isinstance(received_at_ms, (int, float)) and received_at_ms > 0:
        observed_at = datetime.fromtimestamp(received_at_ms / 1000.0, tz=timezone.utc).isoformat()
    source_details = {}
    if source_key and observed_at:
        source_details[source_key] = {
            "observed_at": observed_at, "event_source": source,
            "creation_signature": str(signature or ""), "creation_slot": int(creation_slot),
        }
    return {
        **(base if isinstance(base, dict) else {}),
        "strategy": STRATEGY_KEY, "entry_mode": "pre_launch", "event_type": "CREATE",
        "event_source": source or "unknown", "creation_signature": str(signature or ""),
        "creation_slot": int(creation_slot), "mint": str(mint or ""),
        "candidate_feed": "sniper_pre_launch_ready_targets",
        "source_keys": [source_key] if source_key and observed_at else [],
        "source_details": source_details,
        "source_status": "attributed" if source_key and observed_at else "unattributed",
        "block0_applicable": None, "block0_fee_sol": None,
        "block0_fee_status": "awaiting_confirmed_transaction",
    }
