"""Pre-Launch Entry policy primitives.

This lane deliberately has no token-quality filters. It only classifies the
technical state of a Pump.fun create event and enforces the independent
operator switch. Actual execution remains delegated to the existing Live
order lifecycle and its wallet/route/idempotency guards.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import time
from typing import Any

from sniper_signal_capture import PRE_LAUNCH_WINDOW_MS


STRATEGY_KEY = "pre_launch_entry"
SETTING_KEY = "pre_launch_entry"


_PRE_LAUNCH_RETRY_MAX_AGE_MS = PRE_LAUNCH_WINDOW_MS
_PRE_LAUNCH_RETRY_FUTURE_SKEW_MS = 10_000
_PRE_LAUNCH_RETRY_MIN_REMAINING_MS = 3_500
PRE_LAUNCH_CHAIN_PROOF_TTL_SECONDS = 10.0


def pre_launch_verified_proofs_get(state: Any, *, mint: str, signature: str,
                                   creator: str, exclude_mayhem: bool,
                                   now_monotonic: float | None = None) -> dict | None:
    """Return only a fresh, successful proof for this exact CREATE identity."""
    if not isinstance(state, dict) or not mint or not signature or not creator:
        return None
    cache = state.get("_preLaunchVerifiedProofs")
    if not isinstance(cache, dict):
        return None
    now = time.monotonic() if now_monotonic is None else float(now_monotonic)
    key = f"{mint}:{signature}:{creator}:{int(bool(exclude_mayhem))}"
    proof = cache.get(key)
    if not isinstance(proof, dict):
        return None
    checked_at = proof.get("checked_at")
    if (not isinstance(checked_at, (int, float)) or isinstance(checked_at, bool)
            or now < checked_at or now - checked_at > PRE_LAUNCH_CHAIN_PROOF_TTL_SECONDS
            or proof.get("creator_is_top20_holder") is not True
            or proof.get("mayhem_status") is not False):
        cache.pop(key, None)
        return None
    return dict(proof)


def pre_launch_verified_proofs_put(state: Any, *, mint: str, signature: str,
                                   creator: str, exclude_mayhem: bool,
                                   mayhem_status: Any, creator_is_top20_holder: Any,
                                   checked_at: float | None = None) -> bool:
    """Cache only affirmative chain evidence; never cache unknown/rejected results."""
    if (not isinstance(state, dict) or not mint or not signature or not creator
            or mayhem_status is not False or creator_is_top20_holder is not True):
        return False
    cache = state.setdefault("_preLaunchVerifiedProofs", {})
    if not isinstance(cache, dict):
        cache = {}
        state["_preLaunchVerifiedProofs"] = cache
    now = time.monotonic() if checked_at is None else float(checked_at)
    key = f"{mint}:{signature}:{creator}:{int(bool(exclude_mayhem))}"
    cache[key] = {
        "checked_at": now,
        "mayhem_status": False,
        "creator_is_top20_holder": True,
    }
    for old_key, proof in list(cache.items()):
        old_at = proof.get("checked_at") if isinstance(proof, dict) else None
        if not isinstance(old_at, (int, float)) or now < old_at or now - old_at > PRE_LAUNCH_CHAIN_PROOF_TTL_SECONDS:
            cache.pop(old_key, None)
    while len(cache) > 256:
        cache.pop(next(iter(cache)))
    return True


def pre_launch_claim_retry_once(state: Any, create_id: Any, telegram_id: Any,
                                received_at_ms: Any, *, now_ms: int | None = None) -> bool:
    """Allow one bounded retry of a transient preflight failure while CREATE is fresh.

    This is only an in-process retry budget. The durable claim release and the
    canonical SQL BUY preparation remain authoritative; it never authorizes BUY.
    """
    if not isinstance(state, dict):
        return False
    if (not isinstance(create_id, int) or isinstance(create_id, bool) or create_id <= 0
            or not isinstance(telegram_id, int) or isinstance(telegram_id, bool) or telegram_id <= 0
            or isinstance(received_at_ms, bool)):
        return False
    try:
        event_ms = int(received_at_ms)
        current_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    except (TypeError, ValueError, OverflowError):
        return False
    age_ms = current_ms - event_ms
    if (age_ms < -_PRE_LAUNCH_RETRY_FUTURE_SKEW_MS
            or age_ms >= _PRE_LAUNCH_RETRY_MAX_AGE_MS - _PRE_LAUNCH_RETRY_MIN_REMAINING_MS):
        return False

    attempts = state.setdefault("_preLaunchClaimRetryOnce", {})
    if not isinstance(attempts, dict):
        attempts = {}
        state["_preLaunchClaimRetryOnce"] = attempts
    for old_key, attempted_at in list(attempts.items()):
        if (not isinstance(attempted_at, int) or isinstance(attempted_at, bool)
                or current_ms - attempted_at > 30_000 or current_ms < attempted_at - 10_000):
            attempts.pop(old_key, None)
    key = f"{create_id}:{telegram_id}"
    if key in attempts:
        return False
    attempts[key] = current_ms
    while len(attempts) > 256:
        attempts.pop(next(iter(attempts)))
    return True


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
    known_sources = {"pumpdev", "pumpportal", "shredstream", "pumpdata", "shrine"}
    launch_protocol = (
        str(base.get("launch_protocol") or "").strip().lower()
        if isinstance(base, dict) else ""
    )
    launchpad = (
        str(base.get("launchpad") or "").strip().lower()
        if isinstance(base, dict) else ""
    )
    launchpad_slug = "".join(
        character for character in launchpad if character.isalnum() or character in "_-"
    )[:32]
    if source == "shrine" and launch_protocol in {"bonk", "stonkfun", "meteora_dbc"}:
        source_key = f"pre_launch:shrine:{launch_protocol}"
        if launch_protocol == "meteora_dbc" and launchpad_slug not in {"", "meteora", "meteora_dbc"}:
            source_key += f":{launchpad_slug}"
    else:
        source_key = f"pre_launch:{source}" if source in known_sources else None
    observed_at = None
    if isinstance(received_at_ms, (int, float)) and received_at_ms > 0:
        observed_at = datetime.fromtimestamp(received_at_ms / 1000.0, tz=timezone.utc).isoformat()
    source_details = {}
    if source_key and observed_at:
        source_details[source_key] = {
            "observed_at": observed_at,
            "event_source": source,
            "launch_protocol": launch_protocol or None,
            "launchpad": str(base.get("launchpad") or "")[:32] if isinstance(base, dict) else None,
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

