"""Pre-Launch Entry policy primitives.

This lane deliberately has no token-quality filters. It only classifies the
technical state of a Pump.fun create event and enforces the independent
operator switch. Actual execution remains delegated to the existing Live
order lifecycle and its wallet/route/idempotency guards.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from pre_launch_metrics import increment, observe_ms
import time
from typing import Any
import weakref


STRATEGY_KEY = "pre_launch_entry"
SETTING_KEY = "pre_launch_entry"
log = logging.getLogger("zombcash.pre_launch")

PRE_LAUNCH_MAX_EVENT_AGE_MS = 15_000
PRE_LAUNCH_MAX_FUTURE_SKEW_MS = 10_000
PRE_LAUNCH_SUPABASE_ADMISSION_TIMEOUT_SECONDS = 0.25
PRE_LAUNCH_SUPABASE_CALL_TIMEOUT_SECONDS = 4.0
_PRE_LAUNCH_SUPABASE_GATES = weakref.WeakKeyDictionary()


def pre_launch_supabase_request(request, *, priority: str = "background"):
    """Bound Pre-Launch DB calls; keep confirmation and BUY in separate lanes."""
    if not callable(request):
        raise TypeError("pre_launch_supabase_request_requires_callable")
    if priority not in {"background", "buy"}:
        raise ValueError("pre_launch_supabase_priority_invalid")
    if getattr(request, "_pre_launch_gated_priority", None) == priority:
        return request
    base_request = getattr(request, "_pre_launch_base_request", request)
    loop = asyncio.get_running_loop()
    gates = _PRE_LAUNCH_SUPABASE_GATES.get(loop)
    if gates is None:
        gates = {}
        _PRE_LAUNCH_SUPABASE_GATES[loop] = gates
    gate = gates.get(priority)
    if gate is None:
        gate = asyncio.Semaphore(1)
        gates[priority] = gate

    async def wrapped(method, path, payload=None):
        from supabase_priority import _current_priority

        priority_token = _current_priority.set(priority)
        admission_started = time.monotonic()
        try:
            try:
                await asyncio.wait_for(
                    gate.acquire(),
                    timeout=PRE_LAUNCH_SUPABASE_ADMISSION_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError as exc:
                admission_ms = (time.monotonic() - admission_started) * 1000
                observe_ms("db_admission_wait", admission_ms)
                observe_ms(f"db_admission_wait_{priority}", admission_ms)
                increment("db_budget_busy")
                increment(f"db_budget_busy_{priority}")
                log.warning(
                    "[PreLaunch] Supabase admission busy priority=%s path=%s",
                    priority, str(path)[:96],
                )
                raise RuntimeError("pre_launch_supabase_budget_busy") from exc
            admission_ms = (time.monotonic() - admission_started) * 1000
            observe_ms("db_admission_wait", admission_ms)
            observe_ms(f"db_admission_wait_{priority}", admission_ms)
            increment("db_calls")
            increment(f"db_calls_{priority}")
            request_started = time.monotonic()
            try:
                try:
                    result = await asyncio.wait_for(
                        base_request(method, path, payload=payload),
                        timeout=PRE_LAUNCH_SUPABASE_CALL_TIMEOUT_SECONDS,
                    )
                    request_ms = (time.monotonic() - request_started) * 1000
                    observe_ms("db_request", request_ms)
                    observe_ms(f"db_request_{priority}", request_ms)
                    increment("db_success")
                    increment(f"db_success_{priority}")
                    return result
                except asyncio.TimeoutError as exc:
                    request_ms = (time.monotonic() - request_started) * 1000
                    observe_ms("db_request", request_ms)
                    observe_ms(f"db_request_{priority}", request_ms)
                    increment("db_timeouts")
                    increment(f"db_timeouts_{priority}")
                    log.warning(
                        "[PreLaunch] Supabase request timeout priority=%s path=%s",
                        priority, str(path)[:96],
                    )
                    raise RuntimeError("pre_launch_supabase_timeout") from exc
                except Exception:
                    request_ms = (time.monotonic() - request_started) * 1000
                    observe_ms("db_request", request_ms)
                    observe_ms(f"db_request_{priority}", request_ms)
                    increment("db_errors")
                    increment(f"db_errors_{priority}")
                    raise
            finally:
                gate.release()
        finally:
            _current_priority.reset(priority_token)

    wrapped.db_available = getattr(base_request, "db_available", lambda: True)
    wrapped._pre_launch_gated_priority = priority
    wrapped._pre_launch_base_request = base_request
    return wrapped


def pre_launch_event_is_fresh(received_at_ms: Any, *, now_ms: int | None = None) -> bool:
    """Fail closed unless the original CREATE receipt time is within the 15s window."""
    if isinstance(received_at_ms, bool):
        return False
    try:
        event_ms = int(received_at_ms)
        current_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    except (TypeError, ValueError, OverflowError):
        return False
    age_ms = current_ms - event_ms
    return -PRE_LAUNCH_MAX_FUTURE_SKEW_MS <= age_ms <= PRE_LAUNCH_MAX_EVENT_AGE_MS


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
