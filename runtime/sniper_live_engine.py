"""Live entry and exit orchestration. Both loops fail closed behind readiness and global gates."""
from __future__ import annotations

import asyncio
import logging
import inspect
import json
import re
import math
import os
import time
import uuid
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable


from sniper_execution import (
    _get_pump_curve_mayhem_status, _get_pump_curve_state, _solana_rpc_call,
    classify_signature_status, fetch_signature_status,
    live_buy_enabled, live_execution_enabled, live_execution_ready,
    get_wallet_token_balance, get_positive_canonical_sell_balance, LiveExecutionError,
    simulate_pumpportal_sell, simulate_jupiter_sell, simulate_shrine_sell,
)
from sniper_live_lifecycle import submit_live_order, reconcile_unknown_live_orders
from sniper_experimental_policy import (
    experimental_entry_enabled, experimental_runner_enabled, runner_price_exit_reason,
    relative_runner_retraced,
)
from pre_launch_entry import (
    build_live_candidate_attribution, pre_launch_claim_retry_once,
    pre_launch_verified_proofs_get, pre_launch_verified_proofs_put,
    PRE_LAUNCH_CHAIN_PROOF_TTL_SECONDS,
)
from sniper_signal_capture import PRE_LAUNCH_WINDOW_MS
from sniper_lp_guard import LP_GUARD, LOCKED as LP_LOCKED, UNLOCKED as LP_UNLOCKED, PENDING as LP_PENDING, UNKNOWN as LP_UNKNOWN, is_pumpfun_mint

log = logging.getLogger("zombcash.sniper.live_engine")

PRE_LAUNCH_FRESHNESS_ONLY_MODE = True  # TEMPORARY: freshness-only Pre-Launch observation; restore market guards after review.


def _safe_pre_launch_exception_message(exc: Exception) -> str:
    """Keep useful exception context without persisting secrets, URLs or on-chain identifiers."""
    try:
        message = " ".join(str(exc).split())
    except Exception:
        return ""
    message = re.sub(r"https?://\S+", "[url]", message)
    message = re.sub(
        r"(?i)\b(authorization|bearer)\s*[:=]?\s*[^,;\s]+",
        r"\1=[redacted]", message,
    )
    message = re.sub(
        r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|secret(?:_key)?|password)\b\s*[:=]\s*[^,;\s]+",
        r"\1=[redacted]", message,
    )
    message = re.sub(r"\b[1-9A-HJ-NP-Za-km-z]{32,100}\b", "[identifier]", message)
    return message[:160]

LIVE_ENTRY_DATABASE_CHECKS = (
    "fill_ledger", "wallet_bound_orders", "cost_basis", "movement_tracking",
    "order_prepare", "order_transition", "order_wallet_secret", "fill_accounting",
    "price_marking", "fill_reconciliation", "unknown_order_reconciliation",
    "entry_candidates", "exit_monitoring", "exit_retry", "exit_attempt_recording",
    "entry_buy_count_filter", "entry_social_filter", "smart_money_isolated",
)
LIVE_EXIT_DATABASE_CHECKS = (
    "fill_ledger", "wallet_bound_orders", "cost_basis", "movement_tracking",
    "order_prepare", "order_transition", "order_wallet_secret", "fill_accounting",
    "price_marking", "fill_reconciliation", "unknown_order_reconciliation",
    "exit_monitoring", "exit_retry", "exit_attempt_recording", "trailing_exit_tracking",
)


# All Live workers and read-only status endpoints share one health probe.
# This is process-local single-flight + short TTL caching: a burst of callers
# waits on one Supabase RPC instead of exhausting PostgREST's small DB pool.
_LIVE_DB_HEALTH_CACHE: dict[Callable[..., Awaitable[Any]], tuple[float, dict[str, Any] | None]] = {}
_LIVE_DB_HEALTH_INFLIGHT: dict[Callable[..., Awaitable[Any]], asyncio.Task] = {}
_LIVE_DB_HEALTH_SUCCESS_TTL_SECONDS = 60.0
_LIVE_DB_HEALTH_FAILURE_TTL_SECONDS = 5.0


class LiveDatabaseHealthUnavailable(RuntimeError):
    """The health RPC could not be checked; this is not evidence of missing migrations."""


async def get_live_database_health(supabase_request):
    """Return a shared, briefly cached health snapshot; collapse concurrent probes."""
    if not getattr(supabase_request, "db_available", lambda: True)():
        _LIVE_DB_HEALTH_CACHE.pop(supabase_request, None)
        return None
    now = time.monotonic()
    cached = _LIVE_DB_HEALTH_CACHE.get(supabase_request)
    if cached is not None:
        ttl = (
            _LIVE_DB_HEALTH_SUCCESS_TTL_SECONDS
            if isinstance(cached[1], dict)
            else _LIVE_DB_HEALTH_FAILURE_TTL_SECONDS
        )
        if now - cached[0] < ttl:
            return dict(cached[1]) if isinstance(cached[1], dict) else None

    task = _LIVE_DB_HEALTH_INFLIGHT.get(supabase_request)
    if task is None or task.done():
        task = asyncio.create_task(
            supabase_request("POST", "rpc/sniper_live_engine_health", payload={})
        )
        _LIVE_DB_HEALTH_INFLIGHT[supabase_request] = task

    try:
        health = await asyncio.shield(task)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if _LIVE_DB_HEALTH_INFLIGHT.get(supabase_request) is task:
            if any(marker in str(exc).lower() for marker in ("supabase network backoff active", "supabase timeout backoff active", "supabase temporarily unavailable")):
                log.debug("[Sniper] Shared Live database health probe paused by Supabase backoff")
            else:
                log.warning("[Sniper] Shared Live database health probe failed (%s)", type(exc).__name__)
            if getattr(supabase_request, "db_available", lambda: True)():
                _LIVE_DB_HEALTH_CACHE[supabase_request] = (time.monotonic(), None)
            else:
                _LIVE_DB_HEALTH_CACHE.pop(supabase_request, None)
            _LIVE_DB_HEALTH_INFLIGHT.pop(supabase_request, None)
        return None

    if _LIVE_DB_HEALTH_INFLIGHT.get(supabase_request) is task:
        value = health if isinstance(health, dict) else None
        _LIVE_DB_HEALTH_CACHE[supabase_request] = (time.monotonic(), value)
        _LIVE_DB_HEALTH_INFLIGHT.pop(supabase_request, None)
    return dict(health) if isinstance(health, dict) else None


async def _live_database_missing_checks(supabase_request, required_checks):
    """Fail closed, but distinguish an unavailable probe from explicit missing migrations."""
    health = await get_live_database_health(supabase_request)
    if not isinstance(health, dict) or not isinstance(health.get("checks"), dict):
        raise LiveDatabaseHealthUnavailable("live_database_health_unavailable")
    checks = health["checks"]
    return [name for name in required_checks if checks.get(name) is not True]


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)



LIVE_ENTRY_MAX_LATEST_TRADE_AGE_SECONDS = 15  # DEX event/receipt freshness remains tight.
FIRST_LAUNCH_MAX_EVENT_AGE_SECONDS = 10  # Strict event freshness, including queue and execution delay.

# Account-scoped scores from the recent attributed closed-trade ledger.
# A bounded background refresh avoids waiting on analytics in the BUY path.
_LIVE_PROFITABILITY_CACHE: dict[int, tuple[float, dict]] = {}
_LIVE_PROFITABILITY_REFRESH_AT = 0.0
_LIVE_PROFITABILITY_REFRESH_TASK: asyncio.Task | None = None
_LIVE_PROFITABILITY_REFRESH_SECONDS = 120.0
_LIVE_PROFITABILITY_TTL = 600.0


def _live_performance_snapshot(row: dict) -> dict:
    try:
        account = int(row.get("telegram_id") or 0)
    except (TypeError, ValueError):
        return {}
    cached = _LIVE_PROFITABILITY_CACHE.get(account)
    return cached[1] if cached and cached[0] > time.monotonic() else {}


async def _refresh_live_profitability(supabase_request) -> None:
    try:
        priority_context = getattr(supabase_request, "priority_context", None)
        if inspect.isfunction(priority_context) and getattr(priority_context, "__module__", "") == "supabase_priority":
            async with priority_context("background"):
                rows = await supabase_request("POST", "rpc/sniper_live_attribution_performance", payload={})
        else:
            rows = await supabase_request("POST", "rpc/sniper_live_attribution_performance", payload={})
        if not isinstance(rows, list):
            return
        fresh = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                account = int(row.get("telegram_id") or 0)
            except (TypeError, ValueError):
                continue
            if account <= 0:
                continue
            fresh[account] = (time.monotonic() + _LIVE_PROFITABILITY_TTL, {
                key: row.get(key) if isinstance(row.get(key), dict) else {}
                for key in ("route_scores", "source_scores", "pair_scores")
            })
        _LIVE_PROFITABILITY_CACHE.clear()
        _LIVE_PROFITABILITY_CACHE.update(fresh)
    except Exception as exc:
        # Retain a recent snapshot on temporary failure; no hard-coded fallback.
        log.debug("Live attribution performance refresh unavailable (%s)", type(exc).__name__)


def _schedule_live_profitability_refresh(supabase_request) -> None:
    global _LIVE_PROFITABILITY_REFRESH_AT, _LIVE_PROFITABILITY_REFRESH_TASK
    now = time.monotonic()
    if now < _LIVE_PROFITABILITY_REFRESH_AT:
        return
    if _LIVE_PROFITABILITY_REFRESH_TASK is not None and not _LIVE_PROFITABILITY_REFRESH_TASK.done():
        return
    _LIVE_PROFITABILITY_REFRESH_AT = now + _LIVE_PROFITABILITY_REFRESH_SECONDS
    _LIVE_PROFITABILITY_REFRESH_TASK = asyncio.create_task(
        _refresh_live_profitability(supabase_request), name="sniper-live-attribution-performance"
    )


_LIVE_SOURCE_FAMILIES = {
    "gmgn_signal": "gmgn_featured_signal",
    "gmgn_dev_burn": "gmgn_featured_signal",
    "gmgn_volume_burst": "gmgn_featured_signal",
    "telegram:gmgn": "gmgn_featured_signal",
    "dex_latest_boost": "dex_boost",
    "dex_top_boost": "dex_boost",
}


def _shrunk_live_performance(entry) -> float:
    try:
        mean_pct, sample_count = map(float, entry)
        if not math.isfinite(mean_pct) or not math.isfinite(sample_count) or sample_count < 10:
            return 0.0
        confidence = sample_count / (sample_count + 40.0)
        return max(-100.0, min(100.0, mean_pct)) * confidence
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _live_candidate_source_keys(row: dict) -> list[str]:
    keys = row.get("source_keys")
    if not isinstance(keys, list):
        attribution = row.get("source_attribution")
        keys = attribution.get("source_keys") if isinstance(attribution, dict) else []
    return list(dict.fromkeys(str(key) for key in keys if isinstance(key, str) and key))


def _source_profitability_priority(row: dict) -> float:
    """Rank attributed origins by shrunk, observed net P/L; unknown keys stay neutral."""
    keys = _live_candidate_source_keys(row)
    snapshot = _live_performance_snapshot(row)
    sources = snapshot.get("source_scores", {})
    pairs = snapshot.get("pair_scores", {})
    feed = str(row.get("_candidate_feed") or row.get("candidate_feed") or "")
    if feed == "sniper_first_launch_event_candidates":
        launch = next((key for key in keys if key.startswith("launch:")), None)
        trade = next((key for key in keys if key.startswith("trade:")), None)
        pair = pairs.get(f"{launch}|{trade}")
        if pair is not None:
            return _shrunk_live_performance(pair)

    # This special pair is handled separately by the exact-combo priority gate;
    # do not award either component a synthetic standalone bonus.
    families = {}
    for key in keys:
        family = _LIVE_SOURCE_FAMILIES.get(key, key)
        if family in sources:
            families[family] = sources[family]
    if not families:
        return 0.0
    return sum(_shrunk_live_performance(value) for value in families.values()) / len(families)


def _profitability_lane(row: dict) -> str:
    feed = str(row.get("_candidate_feed") or row.get("candidate_feed") or "")
    if feed == "sniper_pre_launch_ready_targets" or row.get("strategy") == "pre_launch_entry":
        return "prelaunch"
    if feed == "sniper_first_launch_event_candidates" or row.get("strategy") == "first_launch":
        return "first_launch"
    return str(row.get("execution_route") or "pump")


def _route_profitability_priority(row: dict) -> float:
    return _shrunk_live_performance(_live_performance_snapshot(row).get("route_scores", {}).get(_profitability_lane(row)))


def _entry_risk_budget(row: dict) -> dict | None:
    """Limit concurrent exposure rather than impose a time quarantine.

    A large, materially negative route cohort earns two concurrent positions;
    a small but severely negative source earns the same budget. Unknown/stale
    scores never blacklist a source. DB attribution persists and enforces
    the budget atomically before signing, across every worker.
    """
    if os.getenv("SNIPER_PROFITABILITY_EXPOSURE_GUARD", "true").lower() not in {"1", "true", "yes", "on"}:
        return None
    lane = _profitability_lane(row)
    if lane not in {"prelaunch", "first_launch", "jupiter", "boost_listing", "pump"}:
        return None
    snapshot = _live_performance_snapshot(row)

    def evidence(value, minimum, max_roi):
        try:
            roi, n = map(float, value)
            if math.isfinite(roi) and math.isfinite(n) and n >= minimum and roi <= max_roi:
                return {"lane": lane, "max_parallel": 2, "roi_pct": roi, "samples": int(n)}
        except (TypeError, ValueError, OverflowError):
            pass
        return None

    route_budget = evidence(snapshot.get("route_scores", {}).get(lane), 50, -10.0)
    if route_budget:
        return {**route_budget, "basis": "route"}
    keys = _live_candidate_source_keys(row)
    if lane == "first_launch":
        launch = next((x for x in keys if x.startswith("launch:")), None)
        trade = next((x for x in keys if x.startswith("trade:")), None)
        pair_budget = evidence(snapshot.get("pair_scores", {}).get(f"{launch}|{trade}"), 25, -20.0)
        if pair_budget:
            return {**pair_budget, "basis": "first_launch_pair"}
    # Only an unambiguous Pre-Launch source may gate a lane: multi-provider
    # discovery tags are correlated and cannot establish a causal source.
    if lane == "prelaunch" and len(keys) == 1 and keys[0].startswith("pre_launch:"):
        source_budget = evidence(snapshot.get("source_scores", {}).get(keys[0]), 25, -20.0)
        if source_budget:
            return {**source_budget, "basis": "prelaunch_source"}
    return None


async def _profitability_lane_has_capacity(request, telegram_id, budget):
    """Advisory early check; the locked attribution guard remains authoritative."""
    if not budget:
        return True
    try:
        result = await request(
            "POST", "rpc/sniper_live_profitability_lane_available",
            payload={"p_telegram_id": int(telegram_id), "p_lane": budget["lane"]},
        )
        return result is not False
    except asyncio.CancelledError:
        raise
    except Exception:
        # Rolling deploy / unavailable hint: final atomic check still applies.
        return True


def _candidate_profitability_priority(row: dict, now: datetime | None = None) -> float:
    """Combine realized strategy/source quality with the candidate's live signal state."""
    now = now or datetime.now(timezone.utc)
    route_score = _route_profitability_priority(row)
    source_score = _source_profitability_priority(row)
    current_signal_score = _boost_candidate_priority(row, now)
    entry_at = _parse_datetime(row.get("entry_at"))
    route = str(row.get("execution_route") or "pump")
    max_age = 170.0 if route == "boost_listing" else float(LIVE_ENTRY_MAX_LATEST_TRADE_AGE_SECONDS)
    freshness_score = 0.0
    # For Pump/Jupiter, entry_at identifies the first independent BUY event;
    # sorting by a newer tick would chase the impulse and undo earliest-first.
    # Boost/Listing uses discovery observation time, so freshness is meaningful there.
    if route == "boost_listing" and entry_at is not None and max_age > 0:
        age = max(0.0, (now - entry_at).total_seconds())
        freshness_score = 1.5 * (1.0 - min(max_age, age) / max_age)
    return 0.60 * route_score + 0.80 * source_score + 1.25 * current_signal_score + freshness_score


def _candidate_priority_sort_key(row: dict, now: datetime | None = None) -> tuple[bool, float]:
    """Use observed profitability ranking; no unconditional source-pair override."""
    return (not experimental_entry_enabled() and _is_gecko_gmgn_cto_combo(row), _candidate_profitability_priority(row, now))


def _candidate_request_priority(row: dict, now: datetime | None = None) -> str:
    """Use profitability rank; legacy exact-pair priority is rollback-only."""
    if not experimental_entry_enabled() and _is_gecko_gmgn_cto_combo(row):
        return "buy_top"
    return "buy_low" if _candidate_profitability_priority(row, now) <= -5.0 else "buy"


async def _submit_live_candidate_order(request_client, submit_order, row, **kwargs):
    """Apply the ranked candidate's shared-DB request priority only during order preparation."""
    priority_context = getattr(request_client, "priority_context", None)
    # The production request wrapper exposes the real async-contextmanager
    # factory. Test doubles (notably AsyncMock) may synthesize arbitrary
    # callable attributes; ignore those rather than treating them as a gate.
    if inspect.isfunction(priority_context) and getattr(priority_context, "__module__", "") == "supabase_priority":
        async with priority_context(_candidate_request_priority(row)):
            return await submit_order(**kwargs)
    return await submit_order(**kwargs)


def _select_live_entry_candidates(rows: list, limit: int) -> list[dict]:
    """Stable profitability-first ordering before the batch limit is applied."""
    now = datetime.now(timezone.utc)
    valid = [row for row in rows if isinstance(row, dict)]
    ranked = sorted(valid, key=lambda row: _candidate_priority_sort_key(row, now), reverse=True)
    return ranked[:max(1, min(int(limit), 50))]


def _boost_listing_order_ids(telegram_id: int, mint: str, launch_at: Any, amount: Any) -> tuple[str, str]:
    """Keep legacy Boost identity for lookup, but version new keys by exact SOL amount."""
    amount_value = Decimal(str(amount))
    if not amount_value.is_finite() or amount_value <= 0:
        raise ValueError("invalid_boost_order_amount")
    legacy_name = f"zombcash-live-entry:{int(telegram_id)}:{str(mint)}:{launch_at}"
    legacy_order_id = str(uuid.uuid5(uuid.NAMESPACE_URL, legacy_name))
    amount_key = format(amount_value.normalize(), "f")
    versioned_order_id = str(uuid.uuid5(
        uuid.NAMESPACE_URL, f"{legacy_name}:boost-amount:{amount_key}",
    ))
    return versioned_order_id, legacy_order_id


def _is_gecko_gmgn_cto_combo(row: dict) -> bool:
    """True only when both exact discovery provenance keys are present."""
    details = row.get("source_details")
    details = details if isinstance(details, dict) else {}
    discovery_keys = details.get("discovery_source_keys")
    if isinstance(discovery_keys, list):
        keys = set(discovery_keys)
    else:
        keys = set()
    # The mux's discovery_source_keys are filtered to signals observed no later
    # than the candidate BUY event; do not infer this pair from a generic trade.
    if {"geckoterminal_new_pools", "gmgn_cto"}.issubset(keys):
        return True
    # Compatible rows may expose the already-filtered discovery keys at top level.
    top_level_keys = row.get("source_keys")
    return (
        isinstance(top_level_keys, list)
        and {"geckoterminal_new_pools", "gmgn_cto"}.issubset(set(top_level_keys))
    )


def _prioritize_gecko_gmgn_cto(rows: list[dict]) -> list[dict]:
    """Legacy-only source-pair priority; disabled unless rollback is requested."""
    if experimental_entry_enabled():
        return rows
    return sorted(rows, key=lambda row: not _is_gecko_gmgn_cto_combo(row))


def _live_entry_lot_size(row: dict) -> float:
    """All Live entry strategies use the same configured per-trade lot."""
    return float(row.get("max_trade_sol") or 0)


def _boost_candidate_priority(row: dict, now: datetime) -> float:
    """Soft GMGN priority; old/cumulative tags must not masquerade as fresh signals.

    Uses only the source attribution already returned by the mux. Unknown
    metrics and other sources remain eligible; no new network checks or gates.
    """
    details = row.get("source_details")
    if not isinstance(details, dict):
        return 0.0
    discovery = details.get("discovery_source_details", details)
    if not isinstance(discovery, dict):
        return 0.0
    signals = []
    for key, detail in discovery.items():
        if (key != "telegram:gmgn" and not key.startswith("gmgn_")) or not isinstance(detail, dict):
            continue
        observed = _parse_datetime(detail.get("observed_at"))
        message = _parse_datetime(detail.get("source_message_at"))
        # A fresh observation of an old Telegram message is not a fresh signal.
        if observed is None or message is None:
            continue
        age = (now - message).total_seconds()
        if -5 <= age <= 180 and -5 <= (now - observed).total_seconds() <= 180:
            signals.append((message, observed, detail))
    if not signals:
        return 0.0
    message, _, detail = max(signals, key=lambda s: (s[0], s[1]))
    metrics = detail.get("metrics")
    if not isinstance(metrics, dict):
        metrics = {}

    def number(key):
        try:
            value = float(metrics.get(key))
            return value if math.isfinite(value) else None
        except (TypeError, ValueError, OverflowError):
            return None

    cap, holders, volume, growth = (number(k) for k in (
        "market_cap_usd", "holders", "volume_5m_usd", "price_change_5m_pct",
    ))
    # Exploratory ranges from the trade audit, not hard eligibility filters.
    # Freshness contributes continuously; a missing value earns no penalty.
    score = 1.0 + 2.0 * (1.0 - min(180.0, max(0.0, (now - message).total_seconds())) / 180.0)
    if cap is not None and 2000 <= cap < 30000:
        score += 1.5
    if holders is not None and 5 <= holders < 50:
        score += 1.0
    if volume is not None and 300 <= volume < 5000:
        score += 1.0
    if growth is not None and growth >= 300:
        score -= 1.0
    if volume is not None and volume >= 20000:
        score -= 0.5
    return max(0.0, score)


async def _load_live_entry_candidate_rows(supabase_request, *, include_dex: bool = False):
    rows = None
    candidate_feed = None
    if include_dex:
        try:
            rows = await supabase_request("POST", "rpc/sniper_live_entry_candidates_mux_v2", payload={})
            if isinstance(rows, list):
                candidate_feed = "sniper_live_entry_candidates_mux_v2"
        except Exception:
            log.debug("Source-aware candidate mux unavailable; trying compatible legacy mux")
        if not isinstance(rows, list):
            try:
                rows = await supabase_request("POST", "rpc/sniper_live_entry_candidates_mux", payload={})
                if isinstance(rows, list):
                    candidate_feed = "sniper_live_entry_candidates_mux"
            except Exception:
                log.debug("DEX candidate mux unavailable; preserving legacy Pump entry scan")
    if not isinstance(rows, list):
        rows = await supabase_request("POST", "rpc/sniper_live_entry_candidates", payload={})
        candidate_feed = "sniper_live_entry_candidates" if isinstance(rows, list) else None
    if isinstance(rows, list) and candidate_feed:
        return [dict(row, _candidate_feed=candidate_feed) if isinstance(row, dict) else row for row in rows]
    return rows


# Cache only definitive Mayhem policy refusals, per user and mint. No RPC
# for the repeated candidate; transient or unknown checks remain retryable.
_MAYHEM_REFUSALS: dict[tuple[int, str], float] = {}
_MAYHEM_REFUSAL_TTL = 300.0
_MAYHEM_REFUSAL_LIMIT = 4096

# A reused terminal order is not a new purchase. Cache its exact cycle,
# without changing the existing deterministic client-order UUID.
_TERMINAL_ENTRY_CYCLES: dict[tuple[int, str, str, str], float] = {}
_TERMINAL_ENTRY_CYCLE_TTL = 1800.0


def _entry_cycle_key(row):
    try:
        user = int(row.get("telegram_id"))
    except (TypeError, ValueError):
        return None
    mint, launch_at = str(row.get("mint") or ""), str(row.get("launch_at") or "")
    lane = str(row.get("execution_route") or "pump")
    if row.get("_candidate_feed") == "sniper_first_launch_event_candidates":
        lane = "first_launch"
    return (user, mint, launch_at, lane) if user > 0 and mint and launch_at else None


def _entry_cycle_cached(row):
    key = _entry_cycle_key(row)
    if key is None:
        return False
    if _TERMINAL_ENTRY_CYCLES.get(key, 0.0) > time.monotonic():
        return True
    _TERMINAL_ENTRY_CYCLES.pop(key, None)
    return False


def _remember_terminal_entry_cycle(row):
    key = _entry_cycle_key(row)
    if key is None:
        return
    if len(_TERMINAL_ENTRY_CYCLES) >= _MAYHEM_REFUSAL_LIMIT:
        now = time.monotonic()
        for old, until in list(_TERMINAL_ENTRY_CYCLES.items()):
            if until <= now:
                _TERMINAL_ENTRY_CYCLES.pop(old, None)
        if len(_TERMINAL_ENTRY_CYCLES) >= _MAYHEM_REFUSAL_LIMIT:
            _TERMINAL_ENTRY_CYCLES.pop(next(iter(_TERMINAL_ENTRY_CYCLES)), None)
    _TERMINAL_ENTRY_CYCLES[key] = time.monotonic() + _TERMINAL_ENTRY_CYCLE_TTL


def _entry_scheduler_eligible(row):
    key = _entry_cycle_key(row)
    if key is None or _mayhem_refused(key[0], key[1]) or _entry_cycle_cached(row):
        return False
    # Read only the existing LP cache, never queue a provider request here.
    # An expired/unknown report stays eligible for the normal entry checks.
    if not is_pumpfun_mint(key[1]) and LP_GUARD.check(key[1], enqueue=False) == LP_UNLOCKED:
        LP_GUARD.record_entry_skip(LP_UNLOCKED)
        return False
    return True



def _mayhem_refused(user: int, mint: str) -> bool:
    key = (user, mint)
    until = _MAYHEM_REFUSALS.get(key, 0.0)
    if until > time.monotonic():
        return True
    _MAYHEM_REFUSALS.pop(key, None)
    return False


def _remember_mayhem_refusal(user: int, mint: str) -> None:
    now = time.monotonic()
    if len(_MAYHEM_REFUSALS) >= _MAYHEM_REFUSAL_LIMIT:
        for key, until in list(_MAYHEM_REFUSALS.items()):
            if until <= now:
                _MAYHEM_REFUSALS.pop(key, None)
        if len(_MAYHEM_REFUSALS) >= _MAYHEM_REFUSAL_LIMIT:
            _MAYHEM_REFUSALS.pop(next(iter(_MAYHEM_REFUSALS)), None)
    _MAYHEM_REFUSALS[(user, mint)] = now + _MAYHEM_REFUSAL_TTL


def clear_mayhem_refusals(user: int) -> None:
    for key in list(_MAYHEM_REFUSALS):
        if key[0] == user:
            _MAYHEM_REFUSALS.pop(key, None)


_VERTICAL_GUARD_CACHE: dict[tuple[int, str, str], tuple[float, str]] = {}
_VERTICAL_GUARD_INFLIGHT: dict[tuple[int, str, str], asyncio.Task] = {}
_VERTICAL_GUARD_CACHE_TTL_SECONDS = 1.25


async def _live_vertical_reversal_guard(supabase_request, mint: str, live_state=None, source_details=None) -> str:
    """Single-flight identical per-mint/source checks; never queue duplicate RPCs."""
    mint = str(mint or "")
    if mint == "6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump":
        return "allow"
    details = source_details if isinstance(source_details, dict) else {}
    cache_key = (id(supabase_request), mint, json.dumps(details, sort_keys=True, separators=(",", ":"), default=str))
    now = time.monotonic()
    cached = _VERTICAL_GUARD_CACHE.get(cache_key)
    if cached and now - cached[0] <= _VERTICAL_GUARD_CACHE_TTL_SECONDS:
        action = cached[1]
    else:
        task = _VERTICAL_GUARD_INFLIGHT.get(cache_key)
        if task is None:
            async def _request_guard():
                result = await supabase_request(
                    "POST", "rpc/sniper_live_vertical_reversal_guard",
                    payload={"p_mint": mint, "p_source_details": details},
                )
                row = result[0] if isinstance(result, list) and result else result
                if not isinstance(row, dict):
                    log.warning("[Sniper][VerticalGuard] DEFER BUY mint=%s reason=guard_unavailable", mint)
                    return "defer_buy"
                action = str(row.get("action") or "defer_buy")
                reason = str(row.get("reason") or "guard_reason_unavailable")[:128]
                if action != "allow":
                    log.warning("[Sniper][VerticalGuard] action=%s mint=%s reason=%s", action, mint, reason)
                elif reason == "fresh_base_and_independent_demand_confirmed":
                    log.info("[Sniper][VerticalGuard] ALLOW BUY mint=%s reason=%s", mint, reason)
                return action
            task = asyncio.create_task(_request_guard(), name="sniper-vertical-guard")
            _VERTICAL_GUARD_INFLIGHT[cache_key] = task
        try:
            action = await asyncio.shield(task)
            if action not in {"allow", "defer_buy", "emergency_exit"}:
                action = "defer_buy"
            _VERTICAL_GUARD_CACHE[cache_key] = (time.monotonic(), action)
            if len(_VERTICAL_GUARD_CACHE) > 2048:
                cutoff = time.monotonic() - _VERTICAL_GUARD_CACHE_TTL_SECONDS
                for key, value in list(_VERTICAL_GUARD_CACHE.items()):
                    if value[0] < cutoff:
                        _VERTICAL_GUARD_CACHE.pop(key, None)
        finally:
            if _VERTICAL_GUARD_INFLIGHT.get(cache_key) is task and task.done():
                _VERTICAL_GUARD_INFLIGHT.pop(cache_key, None)
    if action == "emergency_exit" and isinstance(live_state, dict):
        wake = live_state.get("_liveExitWakeEvent")
        if isinstance(wake, asyncio.Event):
            wake.set()
    return action


async def process_live_entry_candidates(
    supabase_request: Callable[..., Awaitable[Any]],
    *,
    submit_order: Callable[..., Awaitable[dict]] = submit_live_order,
    limit: int = 20,
    include_dex: bool = False,
    prefetched_rows: Any = None,
    launch_enabled: asyncio.Event | None = None,
    live_state: dict | None = None,
) -> dict:
    sweep_started = time.monotonic()
    rows = prefetched_rows if prefetched_rows is not None else await _load_live_entry_candidate_rows(
        supabase_request, include_dex=include_dex)
    if not isinstance(rows, list):
        return {
            "checked": 0, "submitted": 0, "confirmed": 0, "unknown": 0,
            "failed": 0, "errors": 1,
            "sweep_ms": round((time.monotonic() - sweep_started) * 1000),
        }
    checked = submitted = confirmed = unknown = failed = errors = stale = capacity_skips = risk_skips = signal_skips = lp_unlocked = lp_unverified = lp_pending = lp_route_unverified = 0
    vertical_deferred = vertical_emergency_exit = 0
    lp_checked = lp_second_checked = lp_unlocked_first = lp_unlocked_second = mayhem_skips = reused_skips = 0
    lp_first_ms_total = lp_first_ms_max = lp_second_ms_total = lp_second_ms_max = 0.0
    # One shared wait budget per sweep: never multiply the LP provider wait by
    # the number of sequential candidates in the batch.
    lp_sweep_wait_deadline: float | None = None
    candidate_ages_ms: list[float] = []
    blocked_users = set()
    risk_blocked_users = set()
    # Rank by recent realized profitability without modifying the hard market gates.
    candidates = _select_live_entry_candidates(rows, limit)
    for row in candidates:
        # PAUSE blocks every not-yet-submitted candidate. An order already inside
        # submit_order is allowed to settle so its signature can be reconciled safely.
        if launch_enabled is not None and not launch_enabled.is_set():
            break
        if not isinstance(row, dict):
            continue
        checked += 1
        try:
            telegram_id = int(row.get("telegram_id"))
            mint = str(row.get("mint") or "")
            launch_at = str(row.get("launch_at") or "")
            exact_gecko_gmgn_cto = _is_gecko_gmgn_cto_combo(row)
            amount = _live_entry_lot_size(row)
            if exact_gecko_gmgn_cto and not experimental_entry_enabled():
                log.info(
                    "[Sniper] exact GeckoTerminal + GMGN CTO combo: priority boost only; configured lot unchanged mint=%s amount_sol=%.8f",
                    mint, amount,
                )
            if telegram_id in blocked_users:
                capacity_skips += 1
                continue
            if telegram_id in risk_blocked_users:
                risk_skips += 1
                continue
            if telegram_id <= 0 or not mint or not launch_at or amount <= 0:
                errors += 1
                continue
            if _mayhem_refused(telegram_id, mint):
                mayhem_skips += 1
                continue
            if _entry_cycle_cached(row):
                reused_skips += 1
                continue
            route = row.get("execution_route", "pump")
            is_boost_listing = route == "boost_listing"
            # Boost/Listing entry_at is the older of discovery and liquidity
            # observation timestamps. Keep a 10s margin before its 180s SQL expiry.
            entry_at = _parse_datetime(row.get("entry_at"))
            now = datetime.now(timezone.utc)
            is_first_launch = str(row.get("_candidate_feed") or "") == "sniper_first_launch_event_candidates"
            entry_max_age = (
                170 if is_boost_listing else
                FIRST_LAUNCH_MAX_EVENT_AGE_SECONDS if is_first_launch else
                LIVE_ENTRY_MAX_LATEST_TRADE_AGE_SECONDS
            )
            if entry_at is None or not now - timedelta(seconds=entry_max_age) <= entry_at <= now + timedelta(seconds=5):
                stale += 1
                continue
            candidate_ages_ms.append(max(0.0, (now - entry_at).total_seconds() * 1000))
            risk_budget = _entry_risk_budget(row)
            if risk_budget and not await _profitability_lane_has_capacity(supabase_request, telegram_id, risk_budget):
                risk_skips += 1
                continue
            legacy_client_order_id = None
            if is_boost_listing:
                client_order_id, legacy_client_order_id = _boost_listing_order_ids(
                    telegram_id, mint, launch_at, amount,
                )
            else:
                client_order_id = str(uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"zombcash-live-entry:{telegram_id}:{mint}:{launch_at}",
                ))
            if route not in {"pump", "jupiter", "boost_listing"}:
                errors += 1
                continue
            route_kwargs = {"pool": "jupiter"} if route == "jupiter" and include_dex else {}
            if route == "boost_listing":
                if not include_dex:
                    errors += 1
                    continue
                route_kwargs = {
                    "pool": "boost_listing",
                    "boost_legacy_client_order_id": legacy_client_order_id,
                }
            if route == "jupiter" and not include_dex:
                errors += 1
                continue
            # Pump.fun candidates bypass LPGuard entirely. Other candidates get
            # one initial decision; LOCKED passes immediately, UNLOCKED blocks,
            # and every other result waits for the in-flight report before one
            # final decision. Only a verified UNLOCKED result blocks entry.
            if is_pumpfun_mint(mint):
                lp_first_status = "pumpfun_bypass"
                log.info("[Sniper][LPGuard] pumpfun_lp_check_skipped route=%s mint=%s", route, mint)
            else:
                lp_checked += 1
                lp_first_started = time.perf_counter()
                lp_first_status = LP_GUARD.check(mint)
                lp_first_elapsed = (time.perf_counter() - lp_first_started) * 1000
                lp_first_ms_total += lp_first_elapsed
                lp_first_ms_max = max(lp_first_ms_max, lp_first_elapsed)
                if lp_first_status == LP_UNLOCKED:
                    lp_unlocked += 1
                    lp_unlocked_first += 1
                    log.warning(
                        "[Sniper][LPGuard] entry_block route=%s mint=%s check=first status=unlocked elapsed_ms=%.2f reason=%s",
                        route, mint, lp_first_elapsed, LP_GUARD.cached_reason(mint),
                    )
                    LP_GUARD.record_entry_skip(LP_UNLOCKED)
                    continue
                if lp_first_status != LP_LOCKED:
                    lp_second_checked += 1
                    lp_second_started = time.perf_counter()
                    if lp_sweep_wait_deadline is None:
                        lp_sweep_wait_deadline = time.monotonic() + 3.2
                    # The first uncertain candidate may use the remaining
                    # provider window. Later candidates re-check against the
                    # same sweep deadline instead of each adding another 3.2s.
                    lp_wait_remaining = max(0.0, lp_sweep_wait_deadline - time.monotonic())
                    if lp_wait_remaining > 0:
                        await LP_GUARD.wait_for_pending(mint, timeout=lp_wait_remaining)
                    lp_second_status = LP_GUARD.check(mint, enqueue=False)
                    lp_second_elapsed = (time.perf_counter() - lp_second_started) * 1000
                    lp_second_ms_total += lp_second_elapsed
                    lp_second_ms_max = max(lp_second_ms_max, lp_second_elapsed)
                    log.info(
                        "[Sniper][LPGuard] second_check route=%s mint=%s first=%s second=%s elapsed_ms=%.2f",
                        route, mint, lp_first_status, lp_second_status, lp_second_elapsed,
                    )
                    if lp_second_status == LP_UNLOCKED:
                        lp_unlocked += 1
                        lp_unlocked_second += 1
                        log.warning(
                            "[Sniper][LPGuard] entry_block route=%s mint=%s check=second status=unlocked reason=%s",
                            route, mint, LP_GUARD.cached_reason(mint),
                        )
                        LP_GUARD.record_entry_skip(LP_UNLOCKED)
                        continue
            vertical_source_details = (
                dict(row.get("source_details"))
                if isinstance(row.get("source_details"), dict) else {}
            )
            vertical_source_details["_candidate_entry"] = {
                "event_at": row.get("entry_at"),
                "price_sol": row.get("entry_price_sol"),
            }
            vertical_action = await _live_vertical_reversal_guard(
                supabase_request, mint, live_state, vertical_source_details
            )
            if vertical_action == "defer_buy":
                vertical_deferred += 1
                continue
            if vertical_action == "emergency_exit":
                vertical_emergency_exit += 1
                log.error("[Sniper][VerticalGuard] EMERGENCY EXIT signalled mint=%s; existing Live Exit Worker awakened", mint)
                continue
            # Recheck freshness after preflight/VerticalGuard immediately before
            # order preparation so a candidate cannot expire in the queue.
            final_entry_at = _parse_datetime(row.get("entry_at"))
            final_now = datetime.now(timezone.utc)
            is_first_launch = str(row.get("_candidate_feed") or "") == "sniper_first_launch_event_candidates"
            final_max_age = (
                170 if is_boost_listing else
                FIRST_LAUNCH_MAX_EVENT_AGE_SECONDS if is_first_launch else
                LIVE_ENTRY_MAX_LATEST_TRADE_AGE_SECONDS
            )
            if final_entry_at is None or not final_now - timedelta(seconds=final_max_age) <= final_entry_at <= final_now + timedelta(seconds=5):
                stale += 1
                log.info("[Sniper] candidate_expired_before_buy mint=%s route=%s max_age_s=%s",
                         mint, route, final_max_age)
                continue
            result = await _submit_live_candidate_order(supabase_request, submit_order, row,
                telegram_id=telegram_id,
                client_order_id=client_order_id,
                mint=mint,
                side="buy",
                amount=amount,
                supabase_request=supabase_request,
                entry_reference_price_sol=row.get("entry_price_sol"),
                entry_event_at=row.get("entry_at") if str(row.get("_candidate_feed") or "") == "sniper_first_launch_event_candidates" else None,
                lp_first_status=lp_first_status,
                source_attribution={
                    **(
                        {"strategy": "first_launch"}
                        if str(row.get("_candidate_feed") or "") == "sniper_first_launch_event_candidates"
                        else {"strategy": "dex" if route == "jupiter" else
                              "boost_listing" if route == "boost_listing" else "pump"}
                    ),
                    "source_keys": row.get("source_keys") if isinstance(row.get("source_keys"), list) else [],
                    "source_details": row.get("source_details") if isinstance(row.get("source_details"), dict) else {},
                    "execution_route": str(route),
                    "source_status": "attributed" if row.get("source_keys") else "candidate_rpc_source_missing",
                    "candidate_feed": str(row.get("_candidate_feed") or ("prefetched_rows" if prefetched_rows is not None else "unknown"))[:64],
                    "entry_risk_budget": _entry_risk_budget(row) or risk_budget,
                    "candidate_snapshot": {
                        "captured_at": final_now.isoformat(),
                        "entry_at": row.get("entry_at"),
                        "entry_price_sol": row.get("entry_price_sol"),
                        "rank": _candidate_profitability_priority(row, final_now),
                    },
                },
                **route_kwargs,
            )
            status = str(result.get("status") or "unknown") if isinstance(result, dict) else "unknown"
            if isinstance(result, dict) and result.get("errorCode") == "live_profitability_lane_capacity":
                # This failure occurred before signing. SQL can admit one safe retry
                # if the signal remains fresh and lane capacity becomes available.
                risk_skips += 1
                continue
            if isinstance(result, dict) and result.get("reused"):
                # Prior order status is not a new submission/fill.
                if status in {"confirmed", "failed", "cancelled", "canceled", "expired"}:
                    _remember_terminal_entry_cycle(row)
                reused_skips += 1
                continue
            if isinstance(result, dict) and result.get("errorCode") == "mayhem_token_excluded":
                _remember_mayhem_refusal(telegram_id, mint)
                mayhem_skips += 1
                continue
            if isinstance(result, dict) and result.get("errorCode") in {"live_lp_unlocked", "live_lp_unverified", "live_lp_route_unverified"}:
                if result["errorCode"] == "live_lp_unlocked":
                    lp_unlocked += 1
                    LP_GUARD.record_entry_skip(LP_UNLOCKED)
                elif result["errorCode"] == "live_lp_route_unverified":
                    lp_route_unverified += 1
                    LP_GUARD.record_entry_skip("route_unverified")
                else:
                    lp_unverified += 1
                    LP_GUARD.record_entry_skip(LP_UNKNOWN)
                continue
            if status in {"prepared", "broadcasting", "submitted"}:
                submitted += 1
            elif status == "confirmed":
                confirmed += 1
            elif status == "failed":
                failed += 1
            else:
                unknown += 1
        except Exception as exc:
            detail = str(exc).lower()
            if detail == "mayhem_token_excluded":
                _remember_mayhem_refusal(telegram_id, mint)
                mayhem_skips += 1
                log.info("[Sniper] Mayhem policy refusal cached mint=%s", mint)
                continue
            if detail == "live_lp_unlocked":
                lp_unlocked += 1
                LP_GUARD.record_entry_skip(LP_UNLOCKED)
                continue
            if detail == "live_lp_route_unverified":
                lp_route_unverified += 1
                LP_GUARD.record_entry_skip("route_unverified")
                continue
            if detail == "live_lp_unverified":
                lp_unverified += 1
                LP_GUARD.record_entry_skip(LP_UNKNOWN)
                continue
            if "live_entry_signal_stale_or_reversed" in detail or "live_entry_sell_pressure" in detail:
                signal_skips += 1
                continue
            if "live_daily_loss_limit_reached" in detail:
                risk_blocked_users.add(telegram_id)
                risk_skips += 1
                log.info("[Sniper] Entry sweep reached a user's configured daily-loss gate")
                continue
            if "live_max_open_positions_reached" in detail:
                blocked_users.add(telegram_id)
                capacity_skips += 1
                log.info("[Sniper] Remaining entries skipped: final account capacity is full")
                continue
            if (
                "live_position_already_open" in detail
                or "live_buy_already_pending_or_unreconciled" in detail
            ):
                # A duplicate/in-flight guard is mint-scoped. Do not suppress
                # unrelated candidates for the same account while slots remain.
                capacity_skips += 1
                log.info("[Sniper] Candidate skipped by mint-scoped duplicate/in-flight authorization")
                continue
            if "boost_listing_candidate_not_currently_authorized" in detail:
                stale += 1
                log.info("[Sniper] Boost/Listing candidate expired before final SQL authorization mint=%s", mint)
                continue
            if "repeat_buy_not_allowed_after_loss_or_unknown" in detail:
                risk_blocked_users.add(telegram_id)
                risk_skips += 1
                log.info("[Sniper] Entry skipped by final repeat-buy risk authorization gate")
                continue
            errors += 1
            # Preserve exact safe policy/quality codes, not arbitrary exception text
            # which can contain credentials or RPC response bodies.
            safe_codes = {
                "live_execution_globally_disabled", "live_buys_temporarily_disabled",
                "live_user_settings_unavailable", "live_trading_not_armed",
                "mayhem_status_unverified", "mayhem_token_excluded",
                "pump_curve_already_completed", "pump_curve_reserves_unverified",
                "pump_curve_real_reserves_below_minimum", "pump_curve_non_sol_quote_unsupported",
                "pump_buy_cost_simulation_rejected", "pump_buy_cost_simulation_rejected_6002",
                "pump_buy_cost_over_cap",
                "helius_execution_rpc_not_configured", "dex_entry_not_authorized",
                "boost_listing_entry_not_authorized", "boost_listing_candidate_not_currently_authorized",
                "boost_listing_amount_mismatch", "boost_listing_invalid_order_request",
                "boost_prior_order_identity_mismatch", "boost_prior_order_not_safely_retryable",
                "boost_prior_order_execution_ambiguous", "boost_listing_retry_identity_required",
                "invalid_live_order_request", "live_order_idempotency_conflict",
                "live_order_exceeds_max_trade", "active_managed_wallet_required",
                "live_position_already_open", "live_buy_already_pending_or_unreconciled",
                "repeat_buy_not_allowed_after_loss_or_unknown",
                "live_entry_signal_stale_or_reversed", "live_entry_sell_pressure",
                "dex_mint_safety_unverified", "dex_mint_authority_active",
                "dex_mint_layout_unverified", "dex_mint_extension_unsafe",
            }
            matched_safe_code = next((code for code in safe_codes if code in detail), None)
            reason = matched_safe_code or (detail if detail in safe_codes else type(exc).__name__)
            # Include only non-secret candidate context. This is essential for
            # diagnosing last-mile source authorization races without logging
            # wallet data, signed transactions, or provider response bodies.
            log.warning(
                "Live entry candidate failed (%s) mint=%s route=%s amount=%s",
                reason,
                str(row.get("mint") or "")[:64],
                str(row.get("execution_route") or "pump")[:24],
                str(amount)[:32],
            )
    return {
        "checked": checked, "submitted": submitted, "confirmed": confirmed,
        "unknown": unknown, "failed": failed, "errors": errors,
        "mayhem_skips": mayhem_skips, "reused_skips": reused_skips, "vertical_deferred": vertical_deferred, "vertical_emergency_exit": vertical_emergency_exit, "stale": stale, "capacity_skips": capacity_skips, "risk_skips": risk_skips, "signal_skips": signal_skips,
        "lp_unlocked": lp_unlocked, "lp_unverified": lp_unverified, "lp_pending": lp_pending, "lp_route_unverified": lp_route_unverified,
        "lp_checked": lp_checked, "lp_second_checked": lp_second_checked,
        "lp_unlocked_first": lp_unlocked_first, "lp_unlocked_second": lp_unlocked_second,
        "lp_first_ms_avg": round(lp_first_ms_total / lp_checked, 2) if lp_checked else 0,
        "lp_first_ms_max": round(lp_first_ms_max, 2),
        "lp_second_ms_avg": round(lp_second_ms_total / lp_second_checked, 2) if lp_second_checked else 0,
        "lp_second_ms_max": round(lp_second_ms_max, 2),
        "candidate_age_max_ms": round(max(candidate_ages_ms), 1) if candidate_ages_ms else 0,
        "candidate_age_avg_ms": round(sum(candidate_ages_ms) / len(candidate_ages_ms), 1) if candidate_ages_ms else 0,
        "sweep_ms": round((time.monotonic() - sweep_started) * 1000),
    }


async def _pre_launch_creator_is_holder(creator: str, mint: str) -> bool:
    """Require the CREATE creator to appear among current Solana TOP-20 holder owners."""
    creator, mint = str(creator or "").strip(), str(mint or "").strip()
    if not creator or not mint:
        return False

    largest = await _solana_rpc_call("getTokenLargestAccounts", [mint, {"commitment": "confirmed"}])
    accounts = largest.get("value") if isinstance(largest, dict) else None
    if not isinstance(accounts, list):
        raise RuntimeError("pre_launch_top20_holders_response_invalid")
    addresses = [
        row.get("address") for row in accounts[:20]
        if isinstance(row, dict) and isinstance(row.get("address"), str)
    ]
    if not addresses:
        raise RuntimeError("pre_launch_top20_holders_empty")

    parsed = await _solana_rpc_call(
        "getMultipleAccounts",
        [addresses, {"encoding": "jsonParsed", "commitment": "confirmed"}],
    )
    values = parsed.get("value") if isinstance(parsed, dict) else None
    if not isinstance(values, list) or len(values) != len(addresses):
        raise RuntimeError("pre_launch_top20_holders_incomplete")

    owners = set()
    unresolved = False
    for account in values:
        if not isinstance(account, dict):
            unresolved = True
            continue
        info = (((account.get("data") or {}).get("parsed") or {}).get("info") or {})
        owner, account_mint = info.get("owner"), info.get("mint")
        if not owner or account_mint != mint:
            unresolved = True
            continue
        owners.add(str(owner))
    if creator in owners:
        return True
    if unresolved:
        raise RuntimeError("pre_launch_top20_holders_unresolved")
    return False


async def _pre_launch_claim_diagnostic(
    supabase_request, target, outcome, reason, *, action="record", order_id=None, details=None,
):
    """Persist the latest Pre-Launch claim outcome without affecting BUY decisions."""
    if not isinstance(target, dict):
        return False
    try:
        create_id = int(target.get("create_id"))
        telegram_id = int(target.get("telegram_id"))
    except (TypeError, ValueError):
        return False
    paths = {
        "record": "rpc/sniper_pre_launch_claim_record_diagnostic",
        "complete": "rpc/sniper_pre_launch_claim_complete_diagnostic",
        "release": "rpc/sniper_pre_launch_claim_release_diagnostic",
    }
    path = paths.get(action)
    if path is None:
        raise ValueError("invalid_pre_launch_claim_diagnostic_action")
    payload = {
        "p_create_id": create_id,
        "p_telegram_id": telegram_id,
        "p_outcome": str(outcome or "processed_no_order")[:48],
        "p_reason": str(reason or "unspecified")[:160],
        "p_details": details if isinstance(details, dict) else {},
    }
    if action == "complete":
        payload["p_order_id"] = order_id
    try:
        result = await supabase_request("POST", path, payload=payload)
        return result is not False
    except Exception as exc:
        log.warning(
            "[Sniper][PreLaunch] claim diagnostic write failed create_id=%s outcome=%s error=%s",
            create_id, payload["p_outcome"], type(exc).__name__,
        )
        return False


async def _pre_launch_retry_claim_once(
    supabase_request, state, target, outcome, reason, *, received_at_ms, details=None,
):
    """Release one transient preflight claim for a single fresh, idempotent retry."""
    try:
        create_id = int(target.get("create_id")) if isinstance(target, dict) else 0
        telegram_id = int(target.get("telegram_id")) if isinstance(target, dict) else 0
    except (TypeError, ValueError):
        create_id = telegram_id = 0
    retry_allowed = pre_launch_claim_retry_once(
        state, create_id, telegram_id, received_at_ms,
    )
    diagnostic_details = dict(details) if isinstance(details, dict) else {}
    if retry_allowed:
        diagnostic_details["retry_attempt"] = 1
        state["preLaunchPreflightRetryReleased"] = int(
            state.get("preLaunchPreflightRetryReleased", 0)
        ) + 1
        action = "release"
        log.info(
            "[Sniper][PreLaunch] transient preflight failure released for one retry "
            "create_id=%s reason=%s", create_id, str(reason)[:96],
        )
    else:
        diagnostic_details["retry_attempts_exhausted"] = True
        action = "record"
    return await _pre_launch_claim_diagnostic(
        supabase_request, target, outcome, reason,
        action=action, details=diagnostic_details,
    )


async def _pre_launch_timed_stage(state: dict, trace: dict, name: str, awaitable):
    """Time one preflight stage and retain the active stage on cancellation/timeout."""
    started = time.monotonic()
    active = trace.setdefault("active", {})
    active[name] = started
    try:
        return await awaitable
    finally:
        elapsed_ms = round(max(0.0, time.monotonic() - started) * 1000.0, 1)
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            trace.setdefault("cancelled_stages", []).append(name)
        trace["last_stage"] = name
        trace["last_stage_elapsed_ms"] = elapsed_ms
        active.pop(name, None)
        trace.setdefault("timings_ms", {})[name] = elapsed_ms
        metrics = state.setdefault("preLaunchPreflightStageMetrics", {})
        metric = metrics.setdefault(name, {"count": 0, "total_ms": 0.0, "max_ms": 0.0})
        metric["count"] = int(metric.get("count", 0)) + 1
        metric["total_ms"] = round(float(metric.get("total_ms", 0.0)) + elapsed_ms, 1)
        metric["max_ms"] = max(float(metric.get("max_ms", 0.0)), elapsed_ms)


async def pre_launch_entry_worker(supabase_request, state: dict, settings_loader,
                                  *, sleep=asyncio.sleep, admission=None) -> None:
    """Keep a bounded CREATE pipeline without dropping claims on admission changes."""
    from sniper_execution import LiveExecutionDisabled, live_buy_enabled, live_execution_enabled, live_execution_ready
    from supabase_priority import priority_context

    pipeline_limit = 2
    semaphore = asyncio.Semaphore(pipeline_limit)
    # Preserve main's two guarded BUY lanes; canonical prepare serializes
    # per-user DB reservations and enforces the global open-position limit.
    active: dict[tuple, asyncio.Task] = {}

    async def _preflight(target, stage_trace):
        if not isinstance(target, dict):
            return None
        mint = str(target.get("mint") or "")
        signature = str(target.get("creation_signature") or "")
        slot = target.get("creation_slot")
        if not mint or not signature or not isinstance(slot, int):
            await _pre_launch_claim_diagnostic(
                supabase_request, target, "preflight_error", "invalid_create_target",
            )
            return None
        base_attribution = target.get("attribution") if isinstance(target.get("attribution"), dict) else {}
        received_ms = base_attribution.get("pre_launch_received_at_ms")
        if not isinstance(received_ms, (int, float)):
            await _pre_launch_claim_diagnostic(
                supabase_request, target, "preflight_error", "missing_received_at",
            )
            return None
        proof_started = time.monotonic()
        creator = str(target.get("creator") or "").strip()
        if isinstance(received_ms,(int,float)) and int(time.time()*1000)-received_ms >= PRE_LAUNCH_WINDOW_MS:
            state["preLaunchEntryStaleDrops"] = int(state.get("preLaunchEntryStaleDrops",0))+1
            await _pre_launch_claim_diagnostic(
                supabase_request, target, "stale_drop", "stale_before_chain_checks",
            )
            return None
        early_attribution = build_live_candidate_attribution(
            base_attribution, mint=mint, signature=signature,
            creation_slot=slot, received_at_ms=received_ms,
        )
        early_budget = None
        if not PRE_LAUNCH_FRESHNESS_ONLY_MODE:
            early_budget = _entry_risk_budget({**early_attribution, "telegram_id": target.get("telegram_id")})
            if early_budget and not await _pre_launch_timed_stage(
                state, stage_trace, "profitability_capacity",
                _profitability_lane_has_capacity(supabase_request, target.get("telegram_id"), early_budget),
            ):
                state["preLaunchProfitabilitySkips"] = int(state.get("preLaunchProfitabilitySkips", 0)) + 1
                await _pre_launch_claim_diagnostic(
                    supabase_request, target, "deferred", "profitability_lane_full_before_preflight",
                    action="release",
                )
                return None
        attribution = {
            **build_live_candidate_attribution(
                base_attribution, mint=mint, signature=signature,
                creation_slot=slot, received_at_ms=received_ms,
            ),
            "bonding_curve": target.get("bonding_curve"),
            "creator": creator,
        }
        if not PRE_LAUNCH_FRESHNESS_ONLY_MODE:
            # Chain proofs are stable for a short, explicit TTL. A 3-second
            # scheduling delay must not trigger duplicate RPC checks when these
            # exact CREATE/creator proofs are still valid. Dynamic DB market gates
            # below are always re-evaluated before BUY.
            exclude_mayhem = base_attribution.get("exclude_mayhem", True) is not False
            creator = str(target.get("creator") or "").strip()
            cached_proofs = pre_launch_verified_proofs_get(
                state, mint=mint, signature=signature, creator=creator,
                exclude_mayhem=exclude_mayhem,
            )
            if cached_proofs is not None:
                mayhem_status = cached_proofs["mayhem_status"]
                holder_result = cached_proofs["creator_is_top20_holder"]
                proof_started = float(cached_proofs["checked_at"])
                stage_trace["proof_cache_reused"] = True
                state["preLaunchChainProofsReused"] = int(state.get("preLaunchChainProofsReused", 0)) + 1
            else:
                mayhem_status = False
                mayhem_task = (
                    asyncio.create_task(_pre_launch_timed_stage(
                        state, stage_trace, "mayhem_check", _get_pump_curve_mayhem_status(mint)
                    )) if exclude_mayhem else None
                )
                holder_task = asyncio.create_task(_pre_launch_timed_stage(
                    state, stage_trace, "creator_holder_check",
                    _pre_launch_creator_is_holder(creator, mint),
                ))
                if mayhem_task is not None:
                    mayhem_result, holder_result = await asyncio.gather(
                        mayhem_task, holder_task, return_exceptions=True
                    )
                    mayhem_status = None if isinstance(mayhem_result, BaseException) else mayhem_result
                else:
                    holder_result = await holder_task
                if (not (exclude_mayhem and mayhem_status is None)
                        and not isinstance(holder_result, BaseException)
                        and mayhem_status is False and holder_result is True):
                    proof_started = time.monotonic()
                    pre_launch_verified_proofs_put(
                        state, mint=mint, signature=signature, creator=creator,
                        exclude_mayhem=exclude_mayhem, mayhem_status=mayhem_status,
                        creator_is_top20_holder=holder_result, checked_at=proof_started,
                    )
            if exclude_mayhem and mayhem_status is True:
                state["preLaunchMayhemSkipped"] = int(state.get("preLaunchMayhemSkipped", 0)) + 1
                await _pre_launch_claim_diagnostic(
                    supabase_request, target, "guard_rejected", "mayhem_excluded",
                    action="complete", details={"guard": "mayhem"},
                )
                log.info("[Sniper][PreLaunch] Mayhem token excluded mint=%s", mint[:64])
                return None
            if exclude_mayhem and mayhem_status is None:
                state["preLaunchMayhemUnverified"] = int(state.get("preLaunchMayhemUnverified", 0)) + 1
                await _pre_launch_retry_claim_once(
                    supabase_request, state, target, "preflight_error", "mayhem_status_unverified",
                    received_at_ms=received_ms, details={"stage": "mayhem_check"},
                )
                log.warning("[Sniper][PreLaunch] Mayhem status unverified; BUY blocked mint=%s", mint[:64])
                return None
            if isinstance(holder_result, BaseException):
                state["preLaunchCreatorHolderUnverified"] = int(state.get("preLaunchCreatorHolderUnverified", 0)) + 1
                await _pre_launch_retry_claim_once(
                    supabase_request, state, target, "preflight_error", "creator_holder_lookup_failed",
                    received_at_ms=received_ms,
                    details={"stage": "creator_holder_check", "error_type": type(holder_result).__name__},
                )
                log.warning("[Sniper][PreLaunch] TOP-20 holder lookup failed; BUY blocked mint=%s reason=%s",
                            mint[:64], type(holder_result).__name__)
                return None
            creator_is_holder = holder_result
            if not creator_is_holder:
                state["preLaunchCreatorNotTop20Holder"] = int(state.get("preLaunchCreatorNotTop20Holder", 0)) + 1
                await _pre_launch_claim_diagnostic(
                    supabase_request, target, "guard_rejected", "creator_not_top20_holder",
                    action="complete", details={"guard": "creator_top20_holder"},
                )
                log.info("[Sniper][PreLaunch] creator absent from TOP-20 holders; BUY blocked mint=%s", mint[:64])
                return None

            if isinstance(received_ms,(int,float)) and int(time.time()*1000)-received_ms >= PRE_LAUNCH_WINDOW_MS:
                state["preLaunchEntryStaleDrops"] = int(state.get("preLaunchEntryStaleDrops",0))+1
                await _pre_launch_claim_diagnostic(
                    supabase_request, target, "stale_drop", "stale_before_vertical_guard",
                )
                return None
            attribution = {
                **build_live_candidate_attribution(
                    base_attribution, mint=mint, signature=signature,
                    creation_slot=slot, received_at_ms=received_ms,
                ),
                "bonding_curve": target.get("bonding_curve"),
                "creator": creator,
            }
            # Reuse the production vertical-exhaustion guard for Pre-Launch.
            # The wrapper adds the freshest independent BUY price/time so the
            # same 4x-from-first-buy and reversal checks protect this lane.
            try:
                guard_rows = await _pre_launch_timed_stage(
                    state, stage_trace, "vertical_reversal_guard",
                    supabase_request(
                        "POST", "rpc/sniper_pre_launch_vertical_reversal_guard",
                        payload={"p_mint": mint, "p_source_details": attribution},
                    ),
                )
                guard_row = guard_rows[0] if isinstance(guard_rows, list) and guard_rows else guard_rows
                vertical_action = (
                    str(guard_row.get("action") or "defer_buy")
                    if isinstance(guard_row, dict) else "defer_buy"
                )
                vertical_reason = (
                    str(guard_row.get("reason") or "guard_unavailable")
                    if isinstance(guard_row, dict) else "guard_unavailable"
                )
            except Exception as guard_exc:
                vertical_action, vertical_reason = "defer_buy", type(guard_exc).__name__
            if vertical_action != "allow":
                state["preLaunchVerticalGuardDeferred"] = int(
                    state.get("preLaunchVerticalGuardDeferred", 0)
                ) + 1
                if vertical_action == "defer_buy":
                    await _pre_launch_claim_diagnostic(
                        supabase_request, target, "deferred", vertical_reason,
                        action="release", details={"guard": "vertical_reversal", "action": vertical_action},
                    )
                else:
                    await _pre_launch_claim_diagnostic(
                        supabase_request, target, "guard_rejected", vertical_reason,
                        action="complete", details={"guard": "vertical_reversal", "action": vertical_action},
                    )
                log.info(
                    "[Sniper][PreLaunch] BUY deferred by vertical guard mint=%s reason=%s action=%s",
                    mint[:64], vertical_reason[:96], vertical_action,
                )
                return None
            # Buy close to the observed post-CREATE curve low, not after a
            # multi-buyer momentum burst. Preserve the first-10s low as
            # reference; use the latest observed trade within the 30s CREATE window.
            created_at = datetime.fromtimestamp(received_ms / 1000.0, timezone.utc).isoformat()
            try:
                price_gate_rows = await _pre_launch_timed_stage(
                    state, stage_trace, "curve_low_price_gate",
                    supabase_request(
                        "POST", "rpc/sniper_pre_launch_entry_price_gate",
                        payload={"p_mint": mint, "p_created_at": created_at},
                    ),
                )
                price_gate = (
                    price_gate_rows[0]
                    if isinstance(price_gate_rows, list) and price_gate_rows
                    else price_gate_rows
                )
                price_action = (
                    str(price_gate.get("action") or "defer")
                    if isinstance(price_gate, dict) else "defer"
                )
                price_reason = (
                    str(price_gate.get("reason") or "price_gate_unavailable")
                    if isinstance(price_gate, dict) else "price_gate_unavailable"
                )
            except Exception as price_gate_exc:
                price_action, price_reason = "defer", type(price_gate_exc).__name__
            if price_action != "allow":
                state["preLaunchCurveLowDeferred"] = int(
                    state.get("preLaunchCurveLowDeferred", 0)
                ) + 1
                try:
                    await _pre_launch_claim_diagnostic(
                        supabase_request, target, "deferred", price_reason,
                        action="release", details={"gate": "post_create_curve_low"},
                    )
                except Exception as release_exc:
                    log.warning(
                        "[Sniper][PreLaunch] deferred CREATE claim release failed mint=%s reason=%s",
                        mint[:64], type(release_exc).__name__,
                    )
                log.info(
                    "[Sniper][PreLaunch] BUY waiting for curve-low entry mint=%s reason=%s",
                    mint[:64], price_reason[:96],
                )
                return None
            attribution["entry_price_gate"] = {
                "method": "post_create_local_low",
                "max_premium_pct": 4.0,
                "low_price_sol": price_gate.get("low_price_sol"),
                "observed_price_sol": price_gate.get("last_price_sol"),
                "premium_pct": price_gate.get("premium_pct"),
                "observed_at": price_gate.get("last_event_at"),
            }
            if isinstance(received_ms, (int, float)) and int(time.time() * 1000) - received_ms >= PRE_LAUNCH_WINDOW_MS:
                state["preLaunchEntryStaleDrops"] = int(
                    state.get("preLaunchEntryStaleDrops", 0)
                ) + 1
                await _pre_launch_claim_diagnostic(
                    supabase_request, target, "stale_drop", "stale_after_price_gate",
                    action="complete", details={"stage": "pre_submit_freshness"},
                )
                return None
        else:
            attribution["entry_price_gate"] = {"method": "freshness_only_observation"}
        return target, attribution, received_ms, proof_started

    async def _bounded_preflight(target):
        slot_wait_started = time.monotonic()
        async with semaphore:
            at = (target.get("attribution") or {}).get("pre_launch_received_at_ms") if isinstance(target, dict) and isinstance(target.get("attribution"), dict) else None
            stage_trace = {"active": {}, "timings_ms": {}, "cancelled_stages": []}
            slot_wait_ms = round((time.monotonic() - slot_wait_started) * 1000.0, 1)
            stage_trace["timings_ms"]["preflight_slot_wait"] = slot_wait_ms
            metrics = state.setdefault("preLaunchPreflightStageMetrics", {})
            metric = metrics.setdefault("preflight_slot_wait", {"count": 0, "total_ms": 0.0, "max_ms": 0.0})
            metric["count"] = int(metric.get("count", 0)) + 1
            metric["total_ms"] = round(float(metric.get("total_ms", 0.0)) + slot_wait_ms, 1)
            metric["max_ms"] = max(float(metric.get("max_ms", 0.0)), slot_wait_ms)
            preflight_started = slot_wait_started
            if not isinstance(at, (int, float)):
                await _pre_launch_claim_diagnostic(
                    supabase_request, target, "preflight_error", "missing_received_at",
                )
                return None
            remaining = (PRE_LAUNCH_WINDOW_MS - (int(time.time()*1000)-at))/1000.0
            if remaining <= 0:
                await _pre_launch_claim_diagnostic(
                    supabase_request, target, "stale_drop", "stale_waiting_for_preflight_slot",
                    action="complete", details={
                        "stage": "preflight_slot_wait",
                        "preflight_slot_wait_ms": slot_wait_ms,
                    },
                )
                log.warning(
                    "[Sniper][PreLaunch] CREATE expired in preflight slot queue mint=%s slot_wait_ms=%.1f",
                    str(target.get("mint") or "")[:64], slot_wait_ms,
                )
                return None
            try:
                result = await asyncio.wait_for(
                    _preflight(target, stage_trace), timeout=min(3.0, remaining)
                )
                elapsed_ms = round((time.monotonic() - preflight_started) * 1000.0, 1)
                log.info(
                    "[Sniper][PreLaunch] preflight stages mint=%s outcome=%s total_ms=%.1f stages_ms=%s proof_cache=%s",
                    str(target.get("mint") or "")[:64], "ready" if result is not None else "deferred_or_rejected",
                    elapsed_ms, json.dumps(stage_trace.get("timings_ms", {}), sort_keys=True),
                    "reused" if stage_trace.get("proof_cache_reused") else "fresh",
                )
                return result
            except asyncio.TimeoutError:
                state["preLaunchPreflightTimeouts"] = int(state.get("preLaunchPreflightTimeouts",0))+1
                cancelled = stage_trace.get("cancelled_stages") or []
                timeout_stage = cancelled[-1] if cancelled else stage_trace.get("last_stage") or "unknown"
                elapsed_ms = round((time.monotonic() - preflight_started) * 1000.0, 1)
                timeout_details = {
                    "stage": timeout_stage,
                    "timeout_ms": round(min(3000.0, max(0.0, remaining * 1000.0)), 1),
                    "preflight_elapsed_ms": elapsed_ms,
                    "stage_elapsed_ms": stage_trace.get("last_stage_elapsed_ms"),
                    "stage_timings_ms": stage_trace.get("timings_ms", {}),
                    "cancelled_stages": cancelled,
                }
                log.warning(
                    "[Sniper][PreLaunch] preflight timeout mint=%s stage=%s elapsed_ms=%.1f stage_ms=%s",
                    str(target.get("mint") or "")[:64], timeout_stage, elapsed_ms,
                    json.dumps(timeout_details["stage_timings_ms"], sort_keys=True),
                )
                await _pre_launch_retry_claim_once(
                    supabase_request, state, target, "preflight_timeout", "preflight_deadline_exceeded",
                    received_at_ms=at, details=timeout_details,
                )
                return None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                error_details = {
                    "error_type": type(exc).__name__,
                    "stage": stage_trace.get("last_stage") or "unknown",
                    "preflight_elapsed_ms": round((time.monotonic() - preflight_started) * 1000.0, 1),
                    "stage_timings_ms": stage_trace.get("timings_ms", {}),
                }
                await _pre_launch_retry_claim_once(
                    supabase_request, state, target, "preflight_error", "preflight_exception",                    received_at_ms=at, details=error_details,
                )
                log.warning("[Sniper][PreLaunch] preflight failed (%s)",type(exc).__name__)
                return None

    async def _still_admitted():
        if callable(admission):
            async with priority_context("buy"):
                current, admitted = await asyncio.gather(settings_loader(), admission())
        else:
            async with priority_context("buy"):
                current, admitted = await settings_loader(), True
        current_branch = current.get("pre_launch_entry") if isinstance(current,dict) else None
        if (not isinstance(current_branch,dict) or current_branch.get("enabled") is not True
                or not live_execution_enabled() or not live_buy_enabled() or not live_execution_ready()
                or not admitted):
            return False
        return bool(getattr(supabase_request,"db_available",lambda:True)() and getattr(supabase_request,"market_storage_available",lambda:True)())

    async def _process_target(target):
        handoff_started = False
        submitted = confirmed = unknown = failed = 0
        telegram_id = None
        try:
            ready = await _bounded_preflight(target)
            if ready is None:
                return
            target, attribution, received_ms, proof_started = ready
            telegram_id = int(target.get("telegram_id"))
            amount = float(target.get("max_trade_sol"))
            if telegram_id <= 0 or not math.isfinite(amount) or amount <= 0:
                await _pre_launch_claim_diagnostic(
                    supabase_request, target, "preflight_error", "invalid_order_parameters",
                    action="complete",
                )
                return
            ready_at = time.monotonic()
            if not await _still_admitted():
                await _pre_launch_retry_claim_once(
                    supabase_request, state, target, "deferred", "live_admission_changed",
                    received_at_ms=received_ms, details={"stage": "before_order_handoff"},
                )
                return
            if time.monotonic() - proof_started >= PRE_LAUNCH_CHAIN_PROOF_TTL_SECONDS:
                ready = await _bounded_preflight(target)
                if ready is None:
                    return
                target, attribution, received_ms, proof_started = ready
                if not await _still_admitted():
                    await _pre_launch_retry_claim_once(
                        supabase_request, state, target, "deferred", "live_admission_changed",
                        received_at_ms=received_ms, details={"stage": "after_proof_refresh"},
                    )
                    return
            if (time.monotonic() - proof_started >= PRE_LAUNCH_CHAIN_PROOF_TTL_SECONDS
                    or int(time.time()*1000)-received_ms >= PRE_LAUNCH_WINDOW_MS):
                state["preLaunchEntryStaleDrops"] = int(state.get("preLaunchEntryStaleDrops",0))+1
                await _pre_launch_claim_diagnostic(
                    supabase_request, target, "stale_drop", "stale_before_order_handoff",
                    action="complete",
                    details={"stage": "before_order_handoff", "proof_age_ms": round((time.monotonic() - proof_started) * 1000.0, 1)},
                )
                return
            mint = str(target["mint"])
            signature = str(target["creation_signature"])
            client_order_id = str(uuid.uuid5(
                uuid.NAMESPACE_URL, f"zombcash-pre-launch:{telegram_id}:{mint}:{signature}",
            ))
            if not PRE_LAUNCH_FRESHNESS_ONLY_MODE:
                attribution["entry_risk_budget"] = _entry_risk_budget({
                    **attribution, "telegram_id": telegram_id,
                })
            attribution["candidate_snapshot"] = {
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "entry_at": datetime.fromtimestamp(received_ms / 1000.0, timezone.utc).isoformat(),
            }
            log.info("[Sniper][PreLaunch] BUY handoff queue wait mint=%s wait_ms=%.1f",
                     mint[:64], (time.monotonic()-ready_at)*1000.0)
            handoff_started = True
            launch_protocol = str(attribution.get("launch_protocol") or "").upper()
            execution_pool = (
                "shrine" if launch_protocol in {"BONK", "STONKFUN", "METEORA_DBC"}
                else "pump"
            )
            async with priority_context("buy_top"):
                result = await submit_live_order(
                    telegram_id=telegram_id, client_order_id=client_order_id,
                    mint=mint, side="buy", amount=amount,
                    supabase_request=supabase_request, pool=execution_pool,
                    source_attribution=attribution, pre_launch_entry=True,
                )
            status = str(result.get("status") or "unknown") if isinstance(result, dict) else "unknown"
            order_id = result.get("orderId") if isinstance(result, dict) else None
            order_error = result.get("errorCode") if isinstance(result, dict) else None
            if order_error == "live_profitability_lane_capacity":
                state["preLaunchProfitabilitySkips"] = int(state.get("preLaunchProfitabilitySkips", 0)) + 1
            if order_id and (
                order_error in {"live_profitability_lane_capacity", "buy_prebroadcast_build_failed"}
                or str(order_error or "").startswith("buy_prebroadcast_pumpportal_http_")
            ):
                # Only the existing DB proof may release a post-handoff claim.
                released = await supabase_request(
                    "POST", "rpc/sniper_pre_launch_retry_release",
                    payload={"p_create_id": int(target["create_id"]),
                             "p_telegram_id": telegram_id, "p_order_id": order_id},
                )
                if released is True:
                    return
            await _pre_launch_claim_diagnostic(
                supabase_request, target,
                "order_created" if order_id else "processed_no_order",
                "order_id_present" if order_id else (str(order_error or status or "order_id_missing")[:160]),
                action="complete", order_id=order_id,
                details={"status": status, **({"error_code": str(order_error)[:120]} if order_error else {})},
            )
            if status in {"prepared", "broadcasting", "submitted"}:
                submitted = 1
            elif status == "confirmed":
                confirmed = 1
            elif status in {"failed", "cancelled", "canceled", "expired"}:
                failed = 1
            else:
                unknown = 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failed = 1
            code = str(exc).strip().lower()
            details = {"error_type": type(exc).__name__}
            if (len(code) <= 120 and re.fullmatch(
                    r"(?:live|helius|pumpportal|pump_buy|pump_curve|mayhem|pre_launch|jupiter|wallet|sniper|execution)_[a-z0-9_]+", code)):
                details["error_code"] = code
            safe_message = _safe_pre_launch_exception_message(exc)
            if safe_message:
                details["error_message"] = safe_message
            if not handoff_started:
                # No lifecycle call took place: release at most once while fresh.
                at = (target.get("attribution") or {}).get("pre_launch_received_at_ms") if isinstance(target, dict) and isinstance(target.get("attribution"), dict) else None
                await _pre_launch_retry_claim_once(
                    supabase_request, state, target, "preflight_error", "before_handoff_exception",
                    received_at_ms=at, details=details,
                )
            elif isinstance(exc, LiveExecutionDisabled) and code == "pump_curve_reserves_unverified":
                # This exact lifecycle guard is raised before order_prepare.
                # The executor returns a result (rather than raising) after prepare.
                await _pre_launch_retry_claim_once(
                    supabase_request, state, target, "preflight_error", code,
                    received_at_ms=received_ms, details=details,
                )
            elif isinstance(exc, LiveExecutionDisabled) and code in {
                "pump_curve_non_sol_quote_unsupported",
                "shrine_prelaunch_non_sol_quote_unsupported",
                "pump_curve_already_completed",
            }:
                # These are definitive, pre-order safety rejections rather than
                # execution outages. Complete the CREATE claim and report the
                # exact reason instead of inflating handoff_error metrics.
                await _pre_launch_claim_diagnostic(
                    supabase_request, target, "guard_rejected", code,
                    action="complete", details=details,
                )
            else:
                # A thrown exception does not prove whether prepare/broadcast happened.
                # Never retry or release it here; the durable order reconciler owns it.
                await _pre_launch_claim_diagnostic(
                    supabase_request, target, "handoff_error", "submit_live_order_exception",
                    details=details,
                )
            log.warning(
                "[Sniper][PreLaunch] target failed error_type=%s error_code=%s error_message=%s",
                type(exc).__name__, details.get("error_code", "unclassified"),
                details.get("error_message", "unavailable"),
            )
        finally:
            state["preLaunchEntrySubmitted"] = submitted
            state["preLaunchEntryConfirmed"] = confirmed
            state["preLaunchEntryConfirmedTotal"] = int(state.get("preLaunchEntryConfirmedTotal",0))+confirmed
            state["preLaunchEntryUnknown"] = unknown
            state["preLaunchEntryFailed"] = failed
            state["preLaunchEntryLastAt"] = int(time.time() * 1000)

    async def _wait_ready(timeout):
        wake = state.get("_preLaunchReadyWakeEvent")
        if isinstance(wake, asyncio.Event):
            try:
                await asyncio.wait_for(wake.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
            wake.clear()
        else:
            await sleep(timeout)

    try:
        while True:
            try:
                done = [key for key, task in active.items() if task.done()]
                if done:
                    await asyncio.gather(*(active.pop(key) for key in done), return_exceptions=True)
                state["preLaunchEntryInFlight"] = len(active)
                if len(active) >= pipeline_limit:
                    await asyncio.wait(active.values(), return_when=asyncio.FIRST_COMPLETED)
                    continue
                async with priority_context("buy"):
                    source_settings = await settings_loader()
                branch = source_settings.get("pre_launch_entry") if isinstance(source_settings, dict) else None
                if not isinstance(branch, dict) or branch.get("enabled") is not True:
                    state["preLaunchEntryWorkerStatus"] = "disabled"
                    await sleep(2)
                    continue
                if not live_execution_enabled() or not live_buy_enabled() or not live_execution_ready():
                    state["preLaunchEntryWorkerStatus"] = "live_execution_not_ready"
                    await sleep(2)
                    continue
                admitted = True
                if callable(admission):
                    async with priority_context("buy"):
                        admitted = await admission()
                if (not getattr(supabase_request,"db_available",lambda:True)()
                        or not getattr(supabase_request,"market_storage_available",lambda:True)()
                        or not admitted):
                    state["preLaunchEntryWorkerStatus"] = "capacity_or_storage_wait"
                    await sleep(2)
                    continue
                _schedule_live_profitability_refresh(supabase_request)
                limit = pipeline_limit - len(active)
                started = time.monotonic()
                async with priority_context("buy_top"):
                    targets = await supabase_request(
                        "POST", "rpc/sniper_pre_launch_ready_targets", payload={"p_limit": limit},
                    )
                state["preLaunchReadyTargetsQueryLastMs"] = round((time.monotonic()-started)*1000.0,1)
                if not isinstance(targets, list) or not targets:
                    state["preLaunchEntryWorkerStatus"] = "ready"
                    await _wait_ready(2.5)
                    continue
                wake = state.get("_preLaunchReadyWakeEvent")
                if isinstance(wake, asyncio.Event):
                    wake.clear()
                state["preLaunchReadyTargetsQueryCount"] = int(state.get("preLaunchReadyTargetsQueryCount",0))+1
                now_ms = int(time.time()*1000)
                ages = []
                for row in targets[:limit]:
                    attribution = row.get("attribution") if isinstance(row,dict) else None
                    received = attribution.get("pre_launch_received_at_ms") if isinstance(attribution,dict) else None
                    if isinstance(received,(int,float)):
                        ages.append(max(0,now_ms-int(received)))
                    if not isinstance(row, dict):
                        continue
                    key = (str(row.get("telegram_id") or ""), str(row.get("mint") or ""),
                           str(row.get("creation_signature") or ""))
                    existing = active.get(key)
                    if existing is not None:
                        if not existing.done():
                            # A duplicate cannot authorize another handoff.
                            continue
                        await asyncio.gather(existing, return_exceptions=True)
                    task = asyncio.create_task(_process_target(row))
                    active[key] = task
                    if isinstance(wake, asyncio.Event):
                        task.add_done_callback(lambda _task, event=wake: event.set())
                state["preLaunchReadyTargetsMaxAgeMs"] = max(ages,default=0)
                state["preLaunchEntryTargetClaims"] = int(state.get("preLaunchEntryTargetClaims",0))+len(targets[:limit])
                state["preLaunchEntryInFlight"] = len(active)
                state["preLaunchEntryWorkerStatus"] = "ready"
                log.info("[Sniper][PreLaunch] ready_targets fetched=%s rpc_ms=%.1f oldest_event_age_ms=%s",
                         len(targets[:limit]), state["preLaunchReadyTargetsQueryLastMs"], max(ages,default=0))
                # Yield to the workers so their preflight starts before claiming again.
                await _wait_ready(0.5)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                state["preLaunchEntryWorkerStatus"] = "error"
                state["preLaunchEntryLastError"] = type(exc).__name__
                log.warning("[Sniper][PreLaunch] entry worker failed (%s)", type(exc).__name__)
                await sleep(5)
    finally:
        # Only shutdown cancels active work; admission changes never do.
        for task in active.values():
            task.cancel()
        await asyncio.gather(*active.values(), return_exceptions=True)
        state["preLaunchEntryInFlight"] = 0


def _effective_stop_loss_trigger_pct(stop_loss_pct: float, max_slippage_bps: int) -> float:
    """Trigger the stop early enough to reserve room for execution drift.

    The ledger P/L is mark-based; realized SELL proceeds can be worse while a
    multi-chunk exit is executing. Reserve up to 2.5 percentage points, capped
    at 20% of the configured stop and by the configured on-chain slippage.
    """
    stop = max(0.0, float(stop_loss_pct))
    try:
        slippage_pct = max(0.0, float(max_slippage_bps) / 100.0)
    except (TypeError, ValueError):
        slippage_pct = 0.0
    buffer_pct = min(2.5, stop * 0.20, slippage_pct)
    return max(0.1, stop - buffer_pct)


LIVE_SELL_CHUNK_DEFAULT = Decimal("100000000")
LIVE_SELL_MAX_CHUNKS = 12
LIVE_SELL_AUTO_PROBE_TIMEOUT_SECONDS = 6.0
LIVE_SELL_TRANSIENT_PROBE_RETRY_SECONDS = 3.0
LIVE_EXIT_POSITION_CONCURRENCY = 3
LIVE_SELL_PREFLIGHT_COOLDOWN_SECONDS = 15
_LIVE_SELL_PREFLIGHT_COOLDOWNS: dict[tuple[int, str], float] = {}
_LIVE_SELL_POSITION_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}


def _live_sell_position_lock(telegram_id: int, mint: str) -> asyncio.Lock:
    """Serialize automatic/manual exits for one wallet+mint in this runtime."""
    key = (int(telegram_id), str(mint))
    lock = _LIVE_SELL_POSITION_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _LIVE_SELL_POSITION_LOCKS[key] = lock
    return lock

_LIVE_SELL_PROVIDER_COOLDOWNS: dict[str, float] = {}
LIVE_SELL_PROVIDER_RATE_LIMIT_COOLDOWN_SECONDS = 30.0


def _sell_provider_key(pool: str) -> str:
    # Pump, PumpSwap (pump-amm), Raydium and auto are PumpPortal venues.
    return "pumpportal" if pool in {"auto", "pump", "pump-amm", "raydium"} else pool


def _sell_probe_transient_failure(exc: Exception) -> bool:
    detail = str(exc).lower()
    return (
        isinstance(exc, (asyncio.TimeoutError, OSError))
        or any(marker in detail for marker in (
            "timeout", "timed out", "transport_error", "connection", "rate_limited",
            "unauthorized", "invalid api key", "invalid_api_key", "rpc_unavailable",
            "service_unavailable", "response_invalid", "temporarily_unavailable",
        ))
        or re.search(r"(?:http[=_ ]?|status[=_ ]?)(?:401|403|429|5\d\d)(?:\D|$)", detail) is not None
    )


def _live_sell_provider_rate_limited(provider: str) -> bool:
    until = _LIVE_SELL_PROVIDER_COOLDOWNS.get(str(provider), 0.0)
    if until <= time.monotonic():
        _LIVE_SELL_PROVIDER_COOLDOWNS.pop(str(provider), None)
        return False
    return True


def _record_live_sell_provider_rate_limit(provider: str) -> None:
    _LIVE_SELL_PROVIDER_COOLDOWNS[str(provider)] = (
        time.monotonic() + LIVE_SELL_PROVIDER_RATE_LIMIT_COOLDOWN_SECONDS
    )


def _live_sell_preflight_cooldown_active(telegram_id: int, mint: str) -> bool:
    key = (int(telegram_id), str(mint))
    until = _LIVE_SELL_PREFLIGHT_COOLDOWNS.get(key, 0.0)
    if until <= time.monotonic():
        _LIVE_SELL_PREFLIGHT_COOLDOWNS.pop(key, None)
        return False
    return True


def _record_live_sell_preflight_failure(
    telegram_id: int, mint: str, *, cooldown_seconds: float = LIVE_SELL_PREFLIGHT_COOLDOWN_SECONDS,
) -> None:
    _LIVE_SELL_PREFLIGHT_COOLDOWNS[(int(telegram_id), str(mint))] = (
        time.monotonic() + cooldown_seconds
    )


_LIVE_SELL_ROUTE_FAILURES: dict[tuple[int, str, str], float] = {}


def _sell_route_family(pool: str) -> str:
    if pool in {"auto", "pump", "pump-amm", "raydium", "jupiter", "shrine"}:
        return pool
    return "shrine"


def _remember_live_sell_route_failure(telegram_id: int, mint: str, pool: str, result: dict) -> None:
    if result.get("status") != "failed" or not result.get("orderId"):
        return
    error = str(result.get("errorCode") or "").lower()
    if not any(x in error for x in ("chain_failure", "chain_failed", "transaction_failed", "preflight_failed", "provider_rejected")):
        return
    _deprioritize_sell_route(telegram_id, mint, pool, seconds=20.0)


def _deprioritize_sell_route(telegram_id: int, mint: str, pool: str, *, seconds: float) -> None:
    now = time.monotonic()
    for key, until in list(_LIVE_SELL_ROUTE_FAILURES.items()):
        if until <= now:
            _LIVE_SELL_ROUTE_FAILURES.pop(key, None)
    if len(_LIVE_SELL_ROUTE_FAILURES) >= 2048:
        _LIVE_SELL_ROUTE_FAILURES.pop(next(iter(_LIVE_SELL_ROUTE_FAILURES)), None)
    _LIVE_SELL_ROUTE_FAILURES[(telegram_id, mint, _sell_route_family(pool))] = now + seconds


def _prefer_unfailed_sell_routes(routes, telegram_id, mint):
    now = time.monotonic()
    # Stable reorder only: an otherwise usable route remains the last resort.
    return sorted(routes, key=lambda route: _LIVE_SELL_ROUTE_FAILURES.get(
        (telegram_id, mint, _sell_route_family(route[0])), 0) > now)


def _configured_live_sell_chunk_limit() -> Decimal:
    try:
        value = Decimal(os.getenv(
            "SNIPER_LIVE_SELL_CHUNK_TOKENS", str(LIVE_SELL_CHUNK_DEFAULT)
        ))
    except (TypeError, ValueError, InvalidOperation) as exc:
        raise RuntimeError("invalid_live_sell_chunk_configuration") from exc
    if not value.is_finite() or value < 1 or value >= Decimal("1000000000"):
        raise RuntimeError("invalid_live_sell_chunk_configuration")
    return value


def _sell_overflow_6024(simulation: dict) -> bool:
    detail = str(simulation.get("error") or "") + " " + " ".join(
        str(item) for item in simulation.get("logs", []) if item is not None
    )
    return "6024" in detail or "0x1788" in detail


def _sell_too_little_sol_6003(simulation: dict) -> bool:
    detail = str(simulation.get("error") or "") + " " + " ".join(
        str(item) for item in simulation.get("logs", []) if item is not None
    )
    return "6003" in detail or "0x1773" in detail or "TooLittleSolReceived" in detail or "Too little SOL received" in detail


def _sell_expected_out_lamports(
    simulation: dict, *, expected_exit_sol: Decimal | None,
    candidate: Decimal, remaining: Decimal,
) -> Decimal | None:
    estimates: list[Decimal] = []
    for field in ("minAmountOut", "otherAmountThreshold", "expectedOut", "outAmount"):
        raw = simulation.get(field) if isinstance(simulation, dict) else None
        if raw is None:
            continue
        try:
            value = Decimal(str(raw))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if value.is_finite() and value > 0:
            estimates.append(value)
    if estimates:
        return min(estimates)
    if expected_exit_sol is not None and expected_exit_sol.is_finite() and expected_exit_sol > 0 and remaining > 0:
        return expected_exit_sol * candidate / remaining * Decimal("1000000000")
    return None


def _sell_gross_quote_lamports(simulation: dict) -> Decimal | None:
    """An explicit gross output, never a slippage minimum or a market mark."""
    values = []
    for field in ("outAmount", "expectedOut"):
        try:
            value = Decimal(str(simulation.get(field)))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if value.is_finite() and value > 0:
            values.append(value)
    return max(values) if values else None


def _economic_mark_below_fee(mark: Decimal | None) -> bool:
    return (mark is not None and mark.is_finite()
            and 0 < mark * Decimal("1000000000") < _sell_min_fee_lamports())


def _sell_min_fee_lamports() -> Decimal:
    # One base signature fee plus the configured priority-fee cap (currently 1,000 lamports).
    try:
        priority = Decimal(os.getenv("SNIPER_PRIORITY_FEE_SOL", "0.000001"))
    except (InvalidOperation, TypeError, ValueError):
        priority = Decimal("0.000001")
    if not priority.is_finite() or priority < 0:
        priority = Decimal("0.000001")
    priority = max(priority, Decimal("0.000001"))
    return Decimal("5000") + priority * Decimal("1000000000")


async def _positive_live_sell_balance(public_key: str, mint: str, *, prefer_canonical=False) -> dict:
    """Use a fresh canonical positive lower bound for executable SELLs only.

    An empty/missing ATA, timeout or error is never evidence of zero balance.
    Fall back to the exact owner-wide enumeration in those cases.
    """
    if prefer_canonical:
        try:
            return await get_positive_canonical_sell_balance(public_key, mint)
        except LiveExecutionError:
            return await get_wallet_token_balance(public_key, mint)
    try:
        return await get_wallet_token_balance(public_key, mint)
    except LiveExecutionError as exc:
        if str(exc) != "solana_rpc_request_inconclusive":
            raise
    return await get_positive_canonical_sell_balance(public_key, mint)


async def _prepare_safe_live_sell_chunk(
    supabase_request: Callable[..., Awaitable[Any]],
    *,
    telegram_id: int,
    mint: str,
    remaining: Decimal,
    simulator: Callable[..., Awaitable[dict]] = simulate_pumpportal_sell,
    expected_exit_sol: Decimal | None = None,
    prefer_jupiter: bool = False,
    require_conclusive_routes: bool = False,
    bypass_preflight_cooldown: bool = False,
    preview_details: dict | None = None,
    manual_probe: bool = False,
    parking_probe: bool = False,
    urgent_exit: bool = False,
) -> tuple[Decimal, Decimal, str]:
    """Choose a fresh-quote SELL chunk that passes unsigned on-chain simulation."""
    if not bypass_preflight_cooldown and _live_sell_preflight_cooldown_active(telegram_id, mint):
        raise RuntimeError("live_sell_preflight_cooldown")
    settings, wallet = await asyncio.gather(
        supabase_request("POST", "rpc/sniper_user_settings_get", payload={"p_telegram_id": telegram_id}),
        supabase_request("POST", "rpc/sniper_wallet_get", payload={"p_telegram_id": telegram_id}),
    )
    if (
        not isinstance(settings, dict)
        or not isinstance(wallet, dict)
        or not wallet.get("publicKey")
        or wallet.get("status") != "active"
        or wallet.get("custodyMode") != "managed"
    ):
        raise RuntimeError("active_managed_wallet_required")

    # Preview, parking and burn keep authoritative full-wallet enumeration.
    if require_conclusive_routes or manual_probe:
        balance = await get_wallet_token_balance(str(wallet["publicKey"]), mint)
    else:
        balance = await _positive_live_sell_balance(str(wallet["publicKey"]), mint, prefer_canonical=simulator is simulate_pumpportal_sell)
    if not isinstance(balance, dict):
        raise RuntimeError("wallet_token_balance_unavailable")
    try:
        available = Decimal(str(balance.get("amount", "0")))
        decimals = int(balance.get("decimals", -1))
        slippage_bps = int(settings.get("max_slippage_bps", 300))
    except (TypeError, ValueError, InvalidOperation) as exc:
        raise RuntimeError("wallet_token_balance_invalid") from exc
    if (
        not available.is_finite() or available <= 0
        or not 0 <= decimals <= 18
        or not 1 <= slippage_bps <= 5000
    ):
        raise RuntimeError("wallet_token_balance_invalid")

    unit = Decimal(1).scaleb(-decimals)
    configured_chunk = _configured_live_sell_chunk_limit()

    initial_candidate = min(remaining, available, configured_chunk).quantize(unit, rounding=ROUND_DOWN)
    saw_overflow_6024 = False
    # Irreversible BURN callers may require proof that every SELL provider
    # was actually checked. A timeout, provider cooldown or malformed response
    # is not evidence that the token is unsellable.
    route_check_inconclusive = False
    route_check_inconclusive_reasons: list[str] = []
    route_attempts = [("auto", 8)]
    # Pump tokens may have migrated from the bonding curve to PumpSwap.
    # PumpPortal exposes that venue as "pump-amm"; probing only "pump" and
    # "raydium" misses a distinct executable pool for migrated tokens.
    # Keep each probe unsigned until a route passes the canonical preflight.
    for pool in ("pump", "pump-amm", "raydium"):
        route_attempts.append((pool, 4))
    # Jupiter may reject a large order while a smaller lot is routable. Keep
    # obtaining a fresh quote for each smaller candidate; never sign in preflight.
    route_attempts.append(("shrine", 12))
    route_attempts.append(("jupiter", 5))
    # Urgent execution gets a bounded unsigned probe window. On subsequent
    # sweeps, unsuccessful routes are deprioritized, not marked illiquid.
    urgent_exit = urgent_exit and not manual_probe and not require_conclusive_routes
    urgent_deadline = time.monotonic() + 10.0 if urgent_exit else None
    if urgent_exit:
        route_attempts = [("auto", 2), ("jupiter", 2), ("shrine", 2),
                          ("pump", 2), ("pump-amm", 2), ("raydium", 2)]
    if prefer_jupiter:
        route_attempts.sort(key=lambda route: route[0] != "jupiter")
    if not manual_probe and not require_conclusive_routes:
        route_attempts = _prefer_unfailed_sell_routes(route_attempts, telegram_id, mint)
    if manual_probe:
        # Manual preview/execution must visit all venues before the HTTP
        # deadline. A smaller probe is not proof that a venue is illiquid.
        route_attempts = [(pool, min(attempts, 4 if parking_probe else 2)) for pool, attempts in route_attempts]
    proven_absent_routes: set[str] = set()
    conclusively_checked_routes: set[str] = set()
    for pool, attempts in route_attempts:
        if urgent_deadline is not None and time.monotonic() >= urgent_deadline:
            route_check_inconclusive = True
            route_check_inconclusive_reasons.append("urgent:probe_budget_exhausted")
            break
        candidate = initial_candidate
        shrine_pool_address: str | None = None
        overflow_upper_bound: Decimal | None = None
        slippage_lower_bound: Decimal | None = None
        for _ in range(attempts):
            if candidate < unit:
                break
            if urgent_deadline is not None and time.monotonic() >= urgent_deadline:
                route_check_inconclusive = True
                route_check_inconclusive_reasons.append("urgent:probe_budget_exhausted")
                break
            try:
                provider_key = _sell_provider_key(pool)
                if _live_sell_provider_rate_limited(provider_key):
                    log.info("Live SELL provider cooldown active pool=%s mint=%s", pool, mint)
                    route_check_inconclusive = True
                    route_check_inconclusive_reasons.append(f"{pool}:provider_cooldown")
                    break
                route_simulator = (
                    simulate_jupiter_sell if pool == "jupiter" and simulator is simulate_pumpportal_sell
                    else simulate_shrine_sell if pool == "shrine" and simulator is simulate_pumpportal_sell
                    else simulator
                )
                call = route_simulator(
                    public_key=str(wallet["publicKey"]),
                    mint=mint,
                    amount=float(candidate),
                    max_slippage_bps=slippage_bps,
                    pool=shrine_pool_address or pool,
                    **({"verified_token_decimals": decimals}
                       if pool == "jupiter" and simulator is simulate_pumpportal_sell else {}),
                )
                if manual_probe:
                    simulation = await asyncio.wait_for(call, timeout=4)
                elif not require_conclusive_routes:
                    # Read-only build/simulation only; never time out a signed
                    # submission or its reconciliation.
                    probe_timeout = LIVE_SELL_AUTO_PROBE_TIMEOUT_SECONDS
                    if urgent_deadline is not None:
                        probe_timeout = max(0.05, min(3.5, urgent_deadline-time.monotonic()))
                    simulation = await asyncio.wait_for(call, timeout=probe_timeout)
                else:
                    simulation = await call
            except Exception as exc:
                # Jupiter can have no route for a large lot but quote a smaller
                # one. Retry with a fresh order after halving only that unsigned
                # candidate. Other venue errors move to the next route.
                error_raw = str(exc)
                error_text = error_raw.lower()
                shrine_pool_hint = (
                    re.search(
                        r"this_coin_trades_in_the_pool_([1-9A-HJ-NP-Za-km-z]{32,44})",
                        error_raw,
                    )
                    if pool == "shrine" else None
                )
                if shrine_pool_hint:
                    hinted_pool = shrine_pool_hint.group(1)
                    if hinted_pool != shrine_pool_address:
                        shrine_pool_address = hinted_pool
                        log.warning(
                            "Shrine SELL identified active pool; retrying same unsigned amount mint=%s pool=%s",
                            mint, hinted_pool,
                        )
                        continue
                definitive_no_route = any(marker in error_text for marker in (
                    "no_route", "route_not_found", "no route", "no swap route",
                    "insufficient_liquidity", "pool_not_found", "market_not_found",
                    "token_not_tradable", "not tradable",
                ))
                if require_conclusive_routes and definitive_no_route and (
                    candidate == unit or any(marker in error_text for marker in (
                        "pool_not_found", "market_not_found", "token_not_tradable", "not tradable",
                    ))
                ):
                    proven_absent_routes.add(pool)
                    conclusively_checked_routes.add(pool)
                    break
                if require_conclusive_routes and not definitive_no_route:
                    route_check_inconclusive = True
                    if "429" in error_text or "rate_limited" in error_text:
                        route_detail = "rate_limited"
                    elif isinstance(exc, asyncio.TimeoutError) or "timeout" in error_text or "timed out" in error_text:
                        route_detail = "timeout"
                    elif "http 400" in error_text or "http=400" in error_text or "status=400" in error_text:
                        route_detail = "http_400"
                    elif "http 5" in error_text or "status=5" in error_text:
                        route_detail = "http_5xx"
                    elif re.fullmatch(r"(?:pumpportal|jupiter|shrine|solana)_[a-z0-9_]{1,72}", error_text):
                        # Provider adapters raise stable, code-only LiveExecutionError
                        # identifiers. Preserve these allowlisted codes so BURN
                        # diagnostics distinguish auth/config, HTTP and RPC failures.
                        # Never surface arbitrary exception text, URLs, headers or payloads.
                        route_detail = error_text
                    else:
                        route_detail = type(exc).__name__.lower()
                    route_check_inconclusive_reasons.append(f"{pool}:{route_detail}")
                if "rate_limited" in error_text or "http_429" in error_text or "429" in error_text:
                    route_check_inconclusive = True
                    route_check_inconclusive_reasons.append(f"{pool}:rate_limited")
                    if pool != "jupiter":
                        _record_live_sell_provider_rate_limit(_sell_provider_key(pool))
                        log.warning(
                            "%s SELL provider rate-limited; pausing this provider for %.0fs",
                            pool, LIVE_SELL_PROVIDER_RATE_LIMIT_COOLDOWN_SECONDS,
                        )
                    else:
                        # Jupiter's shared order limiter already honors its
                        # x-ratelimit-reset / Retry-After headers. Do not layer
                        # a second fixed 30s cooldown over that exact reset.
                        log.warning("Jupiter SELL route deferred to shared order cooldown")
                    break
                if _sell_probe_transient_failure(exc):
                    # Smaller sizes cannot repair a transport/provider failure.
                    # Try an independent venue at the original requested amount.
                    route_check_inconclusive = True
                    route_check_inconclusive_reasons.append(f"{pool}:transient")
                    log.warning("SELL route transiently unavailable mint=%s pool=%s type=%s",
                                mint, pool, type(exc).__name__)
                    break
                if pool in {"jupiter", "shrine"} and candidate > unit and (not manual_probe or definitive_no_route):
                    log.warning(
                        "%s SELL quote unavailable; retrying smaller unsigned lot mint=%s amount=%s error=%s",
                        pool, mint, str(candidate), str(exc)[:100],
                    )
                    candidate = (candidate / 2).quantize(unit, rounding=ROUND_DOWN)
                    continue
                log.warning(
                    "Live SELL preflight route unavailable mint=%s pool=%s error=%s",
                    mint, pool, type(exc).__name__,
                )
                break
            if not isinstance(simulation, dict) or not isinstance(simulation.get("ok"), bool):
                route_check_inconclusive = True
                route_check_inconclusive_reasons.append(f"{pool}:malformed_response")
                log.warning("Live SELL preflight returned an inconclusive response mint=%s pool=%s",
                            mint, pool)
                break
            if (simulation.get("ok") is False
                    and simulation.get("error") is None
                    and not simulation.get("logs")):
                route_check_inconclusive = True
                route_check_inconclusive_reasons.append(f"{pool}:empty_rejection")
                break
            simulation_error = simulation.get("error")
            simulation_logs = simulation.get("logs", [])
            overflow_6024 = isinstance(simulation, dict) and _sell_overflow_6024(simulation)
            too_little_sol = isinstance(simulation, dict) and _sell_too_little_sol_6003(simulation)
            saw_overflow_6024 = saw_overflow_6024 or overflow_6024
            if isinstance(simulation, dict) and simulation.get("ok") is True:
                conclusively_checked_routes.add(pool)
                estimated_out = _sell_expected_out_lamports(
                    simulation, expected_exit_sol=expected_exit_sol,
                    candidate=candidate, remaining=remaining,
                )
                minimum_out = _sell_min_fee_lamports()
                if parking_probe and preview_details is not None:
                    gross = _sell_gross_quote_lamports(simulation)
                    if gross is not None and gross >= minimum_out:
                        preview_details["economicAlternativePossible"] = True
                    if (candidate == remaining == available
                            and estimated_out is not None and estimated_out < minimum_out
                            and (gross is None or gross < minimum_out)):
                        preview_details.setdefault("fullPositionBelowFeeRoutes", set()).add(pool)
                        if pool == "jupiter" and gross is not None:
                            preview_details["fullPositionJupiterGrossLamports"] = gross
                if estimated_out is not None and estimated_out < minimum_out:
                    log.warning(
                        "Live SELL chunk rejected as uneconomic mint=%s pool=%s amount=%s expected_out_lamports=%s minimum_fee_lamports=%s",
                        mint, pool, str(candidate), str(estimated_out), str(minimum_out),
                    )
                    if overflow_upper_bound is not None and candidate < overflow_upper_bound:
                        slippage_lower_bound = (
                            candidate if slippage_lower_bound is None
                            else max(slippage_lower_bound, candidate)
                        )
                        next_candidate = (
                            (slippage_lower_bound + overflow_upper_bound) / 2
                        ).quantize(unit, rounding=ROUND_DOWN)
                        if next_candidate > 0 and next_candidate != candidate:
                            candidate = next_candidate
                            continue
                    break
                _LIVE_SELL_PREFLIGHT_COOLDOWNS.pop((telegram_id, mint), None)
                log.info(
                    "Live SELL preflight accepted mint=%s pool=%s amount=%s expected_out_lamports=%s",
                    mint, pool, str(candidate), str(estimated_out) if estimated_out is not None else "unknown",
                )
                if preview_details is not None:
                    preview_details["estimatedOutLamports"] = estimated_out
                execution_pool = f"shrine:{shrine_pool_address}" if pool == "shrine" and shrine_pool_address else pool
                return candidate, unit, execution_pool
            log.warning(
                "Live SELL preflight rejected mint=%s pool=%s amount=%s overflow_6024=%s too_little_sol_6003=%s error=%s logs=%s",
                mint, pool, str(candidate), overflow_6024, too_little_sol,
                str(simulation_error)[:500], [str(line)[:300] for line in simulation_logs[-12:]],
            )
            if not overflow_6024 and not too_little_sol:
                simulation_detail = (str(simulation_error or "") + " " + " ".join(
                    str(line) for line in simulation_logs if line is not None
                )).lower()
                if any(marker in simulation_detail for marker in (
                    "pool_not_found", "market_not_found", "token_not_tradable",
                    "no_route", "no route", "no swap route",
                )):
                    conclusively_checked_routes.add(pool)
                else:
                    route_check_inconclusive = True
                    route_check_inconclusive_reasons.append(f"{pool}:simulation_rejected")
            if overflow_6024:
                overflow_upper_bound = (
                    candidate if overflow_upper_bound is None
                    else min(overflow_upper_bound, candidate)
                )
                reserve_bound = simulation.get("reserve_bound") if isinstance(simulation, dict) else None
                if isinstance(reserve_bound, dict):
                    # A real, SOL-denominated reserve below the already existing
                    # minimum-fee guard cannot produce an economic chunk at ANY size.
                    # Leave the position open and try the next independent route.
                    try:
                        reserve = Decimal(str(reserve_bound["real_quote_reserves_lamports"]))
                        if reserve.is_finite() and 0 <= reserve < _sell_min_fee_lamports():
                            conclusively_checked_routes.add(pool)
                            log.warning("Live SELL reserve below fee floor; skipping venue mint=%s pool=%s reserve=%s",
                                        mint, pool, reserve)
                            break
                    except (KeyError, InvalidOperation, TypeError, ValueError):
                        pass
                if isinstance(reserve_bound, dict) and slippage_lower_bound is None:
                    try:
                        expected_out = Decimal(str(reserve_bound.get("expected_out_lamports") or "0"))
                        real_reserves = Decimal(str(reserve_bound.get("real_quote_reserves_lamports") or "0"))
                        ratio = real_reserves / expected_out if expected_out > 0 else Decimal("0")
                    except (InvalidOperation, TypeError, ValueError, ZeroDivisionError):
                        ratio = Decimal("0")
                    scale = min(Decimal("0.5"), ratio * Decimal("0.8"))
                    next_candidate = (candidate * scale).quantize(unit, rounding=ROUND_DOWN)
                    log.info(
                        "Live SELL reserve-bound chunk resize mint=%s old_amount=%s ratio=%s new_amount=%s",
                        mint, str(candidate), str(ratio), str(next_candidate),
                    )
                elif slippage_lower_bound is not None and slippage_lower_bound < overflow_upper_bound:
                    next_candidate = (
                        (slippage_lower_bound + overflow_upper_bound) / 2
                    ).quantize(unit, rounding=ROUND_DOWN)
                else:
                    next_candidate = (candidate / 2).quantize(unit, rounding=ROUND_DOWN)
            elif too_little_sol and overflow_upper_bound is not None:
                slippage_lower_bound = (
                    candidate if slippage_lower_bound is None
                    else max(slippage_lower_bound, candidate)
                )
                if slippage_lower_bound >= overflow_upper_bound:
                    break
                next_candidate = (
                    (slippage_lower_bound + overflow_upper_bound) / 2
                ).quantize(unit, rounding=ROUND_DOWN)
            else:
                next_candidate = (candidate / 2).quantize(unit, rounding=ROUND_DOWN)
            if next_candidate <= 0 or next_candidate == candidate:
                break
            candidate = next_candidate
        if urgent_exit:
            _deprioritize_sell_route(telegram_id, mint, pool, seconds=12.0)

    # A deadline or provider failure is inconclusive (flagged above). If all
    # bounded attempts returned definitive rejections, report no safe chunk;
    # the caller must still run independent exact-balance/strict-route parking
    # verification before releasing the slot. Never park from this probe alone.
    if manual_probe and require_conclusive_routes and any(pool not in conclusively_checked_routes for pool, _ in route_attempts):
        # Every venue must return a definitive route absence or a well-formed
        # unsigned simulation. Provider errors/cooldowns never prove illiquidity.
        route_check_inconclusive = True
        route_check_inconclusive_reasons.append("manual:bounded_probe_no_safe_route")
    if route_check_inconclusive:
        # A network outage is never proof of illiquidity or grounds for parking.
        # Leave the position active; apply the existing local backoff only for
        # automatic probes to avoid hammering providers.
        if not require_conclusive_routes:
            _record_live_sell_preflight_failure(
                telegram_id, mint, cooldown_seconds=LIVE_SELL_TRANSIENT_PROBE_RETRY_SECONDS,
            )
        # Preserve provider-level categories for diagnostics without exposing raw
        # provider payloads, URLs, credentials, or arbitrary exception text.
        detail = ",".join(dict.fromkeys(route_check_inconclusive_reasons))[:240]
        raise RuntimeError("live_sell_route_check_inconclusive" + (":" + detail if detail else ""))

    _record_live_sell_preflight_failure(telegram_id, mint)
    if (
        expected_exit_sol is not None
        and expected_exit_sol.is_finite()
        and expected_exit_sol > 0
        and expected_exit_sol * Decimal("1000000000") < _sell_min_fee_lamports()
    ):
        log.warning(
            "Live SELL residual below fee floor; eligible for safe slot release mint=%s expected_out_lamports=%s minimum_fee_lamports=%s",
            mint, str(expected_exit_sol * Decimal("1000000000")), str(_sell_min_fee_lamports()),
        )
        raise RuntimeError("live_sell_below_fee_floor")
    log.warning(
        "Live SELL preflight found no safe chunk; backing off mint=%s cooldown_s=%s",
        mint, LIVE_SELL_PREFLIGHT_COOLDOWN_SECONDS,
    )
    raise RuntimeError("live_sell_no_safe_chunk")


_MAYHEM_CURVE_PARK_REASON = "mayhem_curve_below_fee; alternate_routes_unverified; balance_preserved"
_MAYHEM_CURVE_PARK_VERIFICATION = "mayhem_curve_below_fee_alternate_routes_unverified"
_ECONOMIC_PARK_VERIFICATION = "economic_full_position_below_fee_alternate_routes_unverified"
_ECONOMIC_PARK_REASON = "economic_below_fee; alternate_routes_unverified; balance_preserved"


async def _mayhem_curve_reserve_below_fee(mint: str) -> bool:
    """Fresh on-chain proof for non-destructive parking, not for burning."""
    try:
        curve = await _get_pump_curve_state(mint, force_refresh=True)
    except Exception:
        return False
    if (not isinstance(curve, dict) or curve.get("is_mayhem_mode") is not True
            or curve.get("complete") is not False
            or curve.get("quote_mint") not in {
                "11111111111111111111111111111111",
                "So11111111111111111111111111111111111111112",
            }):
        return False
    reserve = curve.get("real_quote_reserves")
    if not isinstance(reserve, int) or isinstance(reserve, bool) or reserve < 0:
        return False
    if Decimal(reserve) >= _sell_min_fee_lamports():
        return False
    log.info("[Sniper] Verified Mayhem curve below SELL fee mint=%s reserve_lamports=%s", mint, reserve)
    return True


async def _verified_live_park_preflight(
    supabase_request: Callable[..., Awaitable[Any]],
    *,
    telegram_id: int,
    mint: str,
    quantity: Decimal,
    simulator: Callable[..., Awaitable[dict]] = simulate_pumpportal_sell,
    expected_exit_sol: Decimal | None = None,
    allow_mayhem_curve_park: bool = False,
    allow_economic_park: bool = False,
) -> tuple[bool, str, Decimal | None]:
    """Prove exact wallet balance and probe SELL venues before parking.

    Mayhem and economic exceptions are for non-destructive slot release only.
    Neither is evidence of universal illiquidity or authorization to burn.
    """
    settings, wallet = await asyncio.gather(
        supabase_request("POST", "rpc/sniper_user_settings_get", payload={"p_telegram_id": telegram_id}),
        supabase_request("POST", "rpc/sniper_wallet_get", payload={"p_telegram_id": telegram_id}),
    )
    if (
        not isinstance(settings, dict)
        or not isinstance(wallet, dict)
        or not wallet.get("publicKey")
        or wallet.get("status") != "active"
        or wallet.get("custodyMode") != "managed"
    ):
        return False, "active_managed_wallet_required", None

    async def exact_positive_balance() -> tuple[Decimal, int] | None:
        raw = await get_wallet_token_balance(str(wallet["publicKey"]), mint)
        if not isinstance(raw, dict):
            return None
        try:
            amount = Decimal(str(raw.get("amount", "0")))
            decimals = int(raw.get("decimals", -1))
        except (InvalidOperation, TypeError, ValueError):
            return None
        if not amount.is_finite() or amount <= 0 or not 0 <= decimals <= 18:
            return None
        unit = Decimal(1).scaleb(-decimals)
        if amount.quantize(unit, rounding=ROUND_DOWN) != quantity.quantize(unit, rounding=ROUND_DOWN):
            return None
        return amount, decimals

    balance = await exact_positive_balance()
    if balance is None:
        return False, "wallet_balance_missing_or_mismatched", None

    mayhem_unverified_alternatives = False
    economic_unverified_alternatives = False
    economic_preview: dict = {}
    probe_started = time.monotonic()
    try:
        await _prepare_safe_live_sell_chunk(
            supabase_request,
            telegram_id=telegram_id,
            mint=mint,
            remaining=balance[0],
            simulator=simulator,
            expected_exit_sol=expected_exit_sol,
            require_conclusive_routes=True,
            bypass_preflight_cooldown=True,
            manual_probe=True,
            parking_probe=True,
            **({"preview_details": economic_preview} if allow_economic_park else {}),
        )
        return False, "safe_sell_route_available", balance[0]
    except RuntimeError as exc:
        detail = str(exc).strip()
        if detail not in {"live_sell_below_fee_floor", "live_sell_no_safe_chunk"}:
            inconclusive_route_probe = (
                detail.startswith("live_sell_route_check_inconclusive")
                or detail in {
                    "solana_rpc_request_inconclusive",
                    "canonical_sell_balance_unverified",
                    "live_sell_route_unavailable",
                    "no_eligible_providers",
                }
                or "rpc" in detail.lower()
                or "provider" in detail.lower()
                or "route_unavailable" in detail.lower()
            )
            # An unavailable venue alone is never evidence. Require a fresh
            # below-fee mark, an explicit full-position gross Jupiter quote,
            # and a successful full-position simulation at a second provider.
            routes = economic_preview.get("fullPositionBelowFeeRoutes", set())
            gross = economic_preview.get("fullPositionJupiterGrossLamports")
            economic_unverified_alternatives = (
                allow_economic_park and inconclusive_route_probe
                and _economic_mark_below_fee(expected_exit_sol)
                and isinstance(gross, Decimal) and 0 < gross < _sell_min_fee_lamports()
                and "jupiter" in routes and bool(routes - {"jupiter"})
                and not economic_preview.get("economicAlternativePossible")
                and time.monotonic() - probe_started <= 60
            )
            mayhem_unverified_alternatives = (
                not economic_unverified_alternatives and allow_mayhem_curve_park
                and inconclusive_route_probe
            )
            if not (economic_unverified_alternatives or mayhem_unverified_alternatives):
                return False, detail[:120] or "sell_route_check_inconclusive", None

    final_balance = await exact_positive_balance()
    if final_balance is None or final_balance != balance:
        return False, "wallet_balance_changed_after_route_probe", None
    if economic_unverified_alternatives:
        if time.monotonic() - probe_started > 60:
            return False, "economic_park_evidence_expired", None
        log.info("[Sniper] Economic park proof: full Jupiter gross=%s lamports; below-fee simulations=%s mint=%s",
                 gross, sorted(routes), mint)
        return True, _ECONOMIC_PARK_VERIFICATION, final_balance[0]
    if mayhem_unverified_alternatives:
        if not await _mayhem_curve_reserve_below_fee(mint):
            return False, "mayhem_curve_proof_missing_or_changed", None
        return True, _MAYHEM_CURVE_PARK_VERIFICATION, final_balance[0]
    return True, "all_sell_routes_checked_no_safe_chunk", final_balance[0]


async def _submit_live_sell_in_chunks(
    supabase_request: Callable[..., Awaitable[Any]],
    *,
    telegram_id: int,
    position_id: str,
    mint: str,
    initial_quantity: Decimal,
    submit_order: Callable[..., Awaitable[dict]],
    simulator: Callable[..., Awaitable[dict]] = simulate_pumpportal_sell,
    allow_manual_exit: bool = False,
    exit_reason: str = "unspecified",
    expected_exit_sol: Decimal | None = None,
    target_quantity: Decimal | None = None,
    prefer_jupiter: bool = False,
) -> dict:
    """Sell a bounded quantity as sequential, freshly simulated and confirmed chunks."""
    # A caller-supplied executor is a complete execution adapter. When it
    # does not supply a simulator, preserve that adapter's own preflight policy
    # rather than silently invoking the built-in PumpPortal simulator against
    # its mock/custom RPC environment. The production default executor always
    # follows the built-in fresh-quote + simulation path below.
    if submit_order is not submit_live_order and simulator is simulate_pumpportal_sell:
        adapter_target = min(initial_quantity, target_quantity) if target_quantity is not None else initial_quantity
        result = await submit_order(
            telegram_id=telegram_id,
            client_order_id=str(uuid.uuid4()),
            mint=mint,
            side="sell",
            amount=float(adapter_target),
            supabase_request=supabase_request,
            allow_manual_exit=allow_manual_exit,
            exit_reason=exit_reason,
        )
        if not isinstance(result, dict):
            return {"status": "unknown", "closed": False, "errorCode": "invalid_execution_result"}
        if result.get("status") == "failed" and result.get("orderId"):
            await supabase_request(
                "POST", "rpc/sniper_live_position_note_exit_attempt",
                payload={"p_position_id": position_id, "p_order_id": str(result["orderId"])},
            )
        return result

    remaining = initial_quantity
    original_quantity = initial_quantity
    target = min(initial_quantity, target_quantity) if target_quantity is not None else initial_quantity
    if not target.is_finite() or target <= 0:
        raise ValueError("invalid_live_sell_target_quantity")
    orders: list[dict] = []
    for _ in range(LIVE_SELL_MAX_CHUNKS):
        if remaining <= 0:
            return {
                "status": "confirmed", "closed": True,
                "remainingAmount": 0, "orders": orders,
            }
        sold_before = original_quantity - remaining
        sell_remaining = target - sold_before
        if sell_remaining <= 0:
            return {
                "status": "confirmed", "closed": False,
                "remainingAmount": float(remaining), "soldAmount": float(sold_before),
                "targetAmount": float(target), "orders": orders,
            }
        bounded_remaining = min(remaining, sell_remaining)
        bounded_expected_sol = (
            expected_exit_sol * bounded_remaining / original_quantity
            if expected_exit_sol is not None and expected_exit_sol.is_finite()
            and expected_exit_sol > 0 and original_quantity > 0 else None
        )
        probe_started_at = time.monotonic()
        chunk, unit, pool = await _prepare_safe_live_sell_chunk(
            supabase_request,
            telegram_id=telegram_id,
            mint=mint,
            remaining=bounded_remaining,
            simulator=simulator,
            expected_exit_sol=bounded_expected_sol,
            **({"prefer_jupiter": True} if prefer_jupiter else {}),
            **({"urgent_exit": True} if exit_reason in {"flash_dump", "vertical_reversal", "stop", "profit_lock", "trailing_profit_exit"} else {}),
        )
        probe_ms = round((time.monotonic() - probe_started_at) * 1000, 1)
        # A fresh quote + successful unsigned simulation proves that a safe
        # route exists again; clear the continuous-unavailability clock before
        # any broadcast, even if the later network submission fails.
        try:
            await supabase_request(
                "POST", "rpc/sniper_live_position_clear_exit_unavailable",
                payload={"p_position_id": position_id},
            )
        except Exception as reset_exc:
            log.warning("[Sniper] Safe-route timer reset failed (%s)", type(reset_exc).__name__)
        submit_started_at = time.monotonic()
        result = await submit_order(
            telegram_id=telegram_id,
            client_order_id=str(uuid.uuid4()),
            mint=mint,
            side="sell",
            amount=float(chunk),
            supabase_request=supabase_request,
            allow_manual_exit=allow_manual_exit,
            exit_reason=exit_reason,
            pool=pool,
            preflight_verified=True,
        )
        if not isinstance(result, dict):
            result = {"status": "unknown", "errorCode": "invalid_execution_result"}
        orders.append(result)
        status = str(result.get("status") or "unknown")
        log.info(
            "[Sniper] SELL execution timing mint=%s reason=%s route=%s status=%s probe_ms=%.1f lifecycle_ms=%.1f",
            mint, exit_reason, _sell_route_family(pool), status, probe_ms,
            (time.monotonic() - submit_started_at) * 1000.0,
        )

        if status == "failed" and result.get("orderId"):
            _remember_live_sell_route_failure(telegram_id, mint, pool, result)
            await supabase_request(
                "POST", "rpc/sniper_live_position_note_exit_attempt",
                payload={
                    "p_position_id": position_id,
                    "p_order_id": str(result["orderId"]),
                },
            )
            # Keep the position open and under the normal exit monitor. A terminal
            # failure releases the order lock; the next sweep retries after a fresh
            # wallet-balance check, fresh quote, and the configured retry cooldown.
            return {
                "status": "failed", "closed": False,
                "remainingAmount": float(remaining), "orders": orders,
                "errorCode": result.get("errorCode"),
            }
        if status != "confirmed":
            return {
                "status": status, "closed": False,
                "remainingAmount": float(remaining), "orders": orders,
                "errorCode": result.get("errorCode"),
            }
        if result.get("fillApplied") is False:
            return {
                "status": "unknown", "closed": False,
                "remainingAmount": float(remaining), "orders": orders,
                "errorCode": "confirmed_fill_not_yet_applied",
            }

        refreshed = await supabase_request(
            "POST", "rpc/sniper_live_open_positions_v3", payload={}
        )
        # A malformed/failed read does not prove that the position closed.
        if not isinstance(refreshed, list):
            return {"status": "unknown", "closed": False,
                    "remainingAmount": float(remaining), "orders": orders,
                    "errorCode": "live_position_refresh_unavailable"}
        updated = next((
            row for row in refreshed
            if isinstance(row, dict)
            and str(row.get("position_id") or "") == position_id
            and int(row.get("telegram_id") or 0) == telegram_id
        ), None) if isinstance(refreshed, list) else None
        if updated is None:
            # The DB snapshot can omit a position during refresh/reconciliation.
            # A missing row is not proof that all SPL tokens were sold: require
            # the just-confirmed SELL signature and exact post-SELL wallet balance.
            order_id = str(result.get("orderId") or "")
            chain_remaining = (
                await _verified_confirmed_sell_wallet_balance(
                    supabase_request, order_id, mint
                ) if order_id else None
            )
            if chain_remaining is None:
                return {
                    "status": "unknown", "closed": False,
                    "remainingAmount": float(remaining), "orders": orders,
                    "errorCode": "position_missing_chain_balance_unverified",
                }
            if chain_remaining > 0:
                return {
                    "status": "confirmed", "closed": False,
                    "remainingAmount": float(chain_remaining), "orders": orders,
                }
            return {
                "status": "confirmed", "closed": True,
                "remainingAmount": 0, "orders": orders,
            }
        try:
            next_remaining = Decimal(str(updated.get("quantity") or "0"))
        except (TypeError, ValueError, InvalidOperation):
            return {
                "status": "unknown", "closed": False,
                "remainingAmount": float(remaining), "orders": orders,
                "errorCode": "updated_position_quantity_invalid",
            }
        if not next_remaining.is_finite() or next_remaining < 0:
            return {
                "status": "unknown", "closed": False,
                "remainingAmount": float(remaining), "orders": orders,
                "errorCode": "updated_position_quantity_invalid",
            }
        if next_remaining <= 0:
            # Never release the slot on DB quantity alone. Confirm the SELL on
            # chain and require zero exact token balance in the execution wallet.
            order_id = str(result.get("orderId") or "")
            chain_remaining = (
                await _verified_confirmed_sell_wallet_balance(
                    supabase_request, order_id, mint
                ) if order_id else None
            )
            if chain_remaining is None:
                return {
                    "status": "unknown", "closed": False,
                    "remainingAmount": float(next_remaining), "orders": orders,
                    "errorCode": "zero_position_chain_balance_unverified",
                }
            if chain_remaining > 0:
                return {
                    "status": "confirmed", "closed": False,
                    "remainingAmount": float(chain_remaining), "orders": orders,
                }
            return {
                "status": "confirmed", "closed": True,
                "remainingAmount": 0, "orders": orders,
            }
        sold_total = original_quantity - next_remaining
        if sold_total >= target or (
            target < original_quantity and sold_total > 0 and target - sold_total < unit
        ):
            # A mint has discrete units. Once the requested partial is filled
            # to within one atomic unit, attempting another chunk is impossible
            # and would prevent durable exit-stage advancement.
            return {
                "status": "confirmed", "closed": False,
                "remainingAmount": float(next_remaining), "soldAmount": float(sold_total),
                "targetAmount": float(target), "orders": orders,
            }
        if next_remaining >= remaining:
            return {
                "status": "unknown", "closed": False,
                "remainingAmount": float(next_remaining), "orders": orders,
                "errorCode": "sell_fill_did_not_reduce_position",
            }
        remaining = next_remaining

    return {
        "status": "partial", "closed": False,
        "remainingAmount": float(remaining), "orders": orders,
        "errorCode": "live_sell_chunk_limit_reached",
    }


async def manual_close_live_position(
    supabase_request: Callable[..., Awaitable[Any]],
    *,
    telegram_id: int,
    position_id: str,
    submit_order: Callable[..., Awaitable[dict]] = submit_live_order,
    simulate_sell: Callable[..., Awaitable[dict]] = simulate_pumpportal_sell,
) -> dict:
    """Close the authenticated user's position, chunking large sells safely."""
    if not isinstance(telegram_id, int) or isinstance(telegram_id, bool) or telegram_id <= 0:
        raise ValueError("invalid_telegram_id")
    try:
        normalized_position_id = str(uuid.UUID(str(position_id)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("invalid_live_position_id") from exc

    rows = await supabase_request("POST", "rpc/sniper_live_open_positions_v3", payload={})
    if not isinstance(rows, list):
        raise RuntimeError("live_positions_unavailable")
    position = next((
        row for row in rows
        if isinstance(row, dict)
        and str(row.get("position_id") or "") == normalized_position_id
        and int(row.get("telegram_id") or 0) == telegram_id
    ), None)
    if position is None:
        raise LookupError("live_position_not_open")

    mint = str(position.get("mint") or "")
    try:
        quantity = Decimal(str(position.get("quantity") or "0"))
    except (TypeError, ValueError, InvalidOperation) as exc:
        raise ValueError("invalid_live_position_quantity") from exc
    if not mint or not quantity.is_finite() or quantity <= 0:
        raise ValueError("invalid_live_position_quantity")

    async with _live_sell_position_lock(telegram_id, mint):
        # Refresh after acquiring the lock: another worker may have sold a chunk
        # while this caller waited, so never reuse a stale token quantity.
        rows = await supabase_request("POST", "rpc/sniper_live_open_positions_v3", payload={})
        if not isinstance(rows, list):
            raise RuntimeError("live_positions_unavailable")
        position = next((
            row for row in rows
            if isinstance(row, dict)
            and str(row.get("position_id") or "") == normalized_position_id
            and int(row.get("telegram_id") or 0) == telegram_id
        ), None)
        if position is None:
            raise LookupError("live_position_not_open")
        quantity = Decimal(str(position.get("quantity") or "0"))
        if not quantity.is_finite() or quantity <= 0:
            raise ValueError("invalid_live_position_quantity")

        previous_exit = str(position.get("last_exit_order_id") or "")
        if previous_exit:
            retry_allowed = await supabase_request(
                "POST", "rpc/sniper_live_exit_retry_allowed",
                payload={"p_order_id": previous_exit, "p_cooldown_seconds": 30},
            )
            manual_6024_retry = False
            if retry_allowed is not True:
                manual_6024_retry = await supabase_request(
                    "POST", "rpc/sniper_live_manual_exit_retry_allowed",
                    payload={
                        "p_telegram_id": telegram_id,
                        "p_position_id": normalized_position_id,
                    },
                )
                if manual_6024_retry is not True:
                    if not await _verified_expired_unknown_sell_retry(
                        supabase_request, previous_exit, mint
                    ):
                        raise RuntimeError("live_exit_already_pending_or_cooldown")
            if retry_allowed is True or manual_6024_retry is True:
                retry_verified = await _verified_retryable_exit_balance(
                    supabase_request, previous_exit, mint,
                    retry_gate_authorized=True,
                    position_id=normalized_position_id,
                    expected_quantity=quantity,
                )
                if not retry_verified:
                    confirmed_balance = await _verified_confirmed_sell_wallet_balance(
                        supabase_request, previous_exit, mint, allow_positive_ata_fallback=True
                    )
                    retry_verified = confirmed_balance is not None and confirmed_balance > 0
                if not retry_verified:
                    raise RuntimeError("live_exit_signature_or_balance_unverified")

        log.info(
            "[Sniper] Manual SELL requested position_id=%s mint=%s route=%s quantity=%s",
            normalized_position_id, mint, position.get("execution_route"), str(quantity),
        )
        return await _run_priority_live_sell(
            supabase_request,
            telegram_id=telegram_id,
            position_id=normalized_position_id,
            mint=mint,
            initial_quantity=quantity,
            submit_order=submit_order,
            simulator=simulate_sell,
            allow_manual_exit=True,
            exit_reason="manual",
            expected_exit_sol=Decimal(str(position.get("expected_exit_sol") or "0")),
        )


async def _verified_expired_unknown_sell_retry(supabase_request, order_id: str, mint: str) -> bool:
    """Allow a retry only after the old signed window expired and wallet still owns tokens."""
    try:
        unknown_rows = await supabase_request("POST", "rpc/sniper_live_unknown_orders", payload={})
        order = next((item for item in unknown_rows if isinstance(item, dict)
                      and str(item.get("order_id") or "") == order_id
                      and str(item.get("side") or "").lower() == "sell"), None) if isinstance(unknown_rows, list) else None
        if not order:
            return False
        created_at = _parse_datetime(order.get("created_at"))
        if created_at is None or (datetime.now(timezone.utc) - created_at).total_seconds() < 180:
            return False
        wallet = await supabase_request(
            "POST", "rpc/sniper_live_order_wallet_get", payload={"p_order_id": order_id}
        )
        if (
            not isinstance(wallet, dict)
            or not wallet.get("publicKey")
            or wallet.get("orderStatus") != "unknown"
            or "signature" not in wallet
            or not await _signed_sell_chain_status_allows_retry(
                str(wallet.get("signature") or "").strip(), "unknown"
            )
        ):
            return False
        balance = await get_wallet_token_balance(str(wallet["publicKey"]), mint)
        amount = Decimal(str(balance.get("amount", "0"))) if isinstance(balance, dict) else Decimal("0")
        allowed_balance = amount.is_finite() and amount > 0
        if not allowed_balance:
            log.info(
                "[Sniper] Live exit retry has no token balance order=%s mint=%s",
                order_id, mint,
            )
        else:
            log.info(
                "[Sniper] Live exit retry balance verified order=%s mint=%s amount=%s",
                order_id, mint, str(amount),
            )
        return allowed_balance
    except (Exception, InvalidOperation) as exc:
        log.warning("Expired unknown SELL retry preflight failed (%s)", type(exc).__name__)
        return False


_EXPIRED_UNKNOWN_SELL_MINT_CHECKS: dict[tuple[int, str], float] = {}


async def _signed_sell_chain_status_allows_retry(signature: str, expected_order_status: str) -> bool:
    """Require chain evidence consistent with the terminal SELL status."""
    if not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{80,100}", str(signature or "")):
        return False
    if expected_order_status not in {"failed", "confirmed", "unknown"}:
        return False
    try:
        chain_status = await fetch_signature_status(signature)
        if isinstance(chain_status, dict):
            classified = classify_signature_status(chain_status)
            if classified == "failed":
                return expected_order_status in {"failed", "unknown"}
            if classified == "confirmed":
                return expected_order_status == "confirmed"
            # A present but non-terminal status (e.g. processed) is not absence.
            return False

        # fetch_signature_status returns None only after its RPC absence quorum.
        # Require a second independent transaction lookup quorum before treating
        # a signed failed SELL as not landed. RPC errors propagate and fail closed.
        transaction = await _solana_rpc_call(
            "getTransaction",
            [signature, {
                "encoding": "json",
                "commitment": "confirmed",
                "maxSupportedTransactionVersion": 0,
            }],
        )
        if transaction is None:
            return expected_order_status in {"failed", "unknown"}
        meta = transaction.get("meta") if isinstance(transaction, dict) else None
        if not isinstance(meta, dict) or "err" not in meta:
            return False
        return (
            expected_order_status in {"failed", "unknown"} and meta.get("err") is not None
        ) or (
            expected_order_status == "confirmed" and meta.get("err") is None
        )
    except Exception as exc:
        log.warning(
            "Signed SELL chain verification failed status=%s (%s)",
            expected_order_status, type(exc).__name__,
        )
        return False


async def _reconcile_failed_sell_external_zero_balance(
    supabase_request: Callable[..., Awaitable[Any]],
    *,
    wallet: dict,
    balance: dict,
    position_id: str,
    order_id: str,
    mint: str,
    expected_quantity: Decimal,
) -> bool:
    """Release a slot only when a failed SELL has no fill and the wallet is exactly empty."""
    try:
        if wallet.get("orderStatus") != "failed" or wallet.get("hasFill") is True:
            return False
        public_key = str(wallet.get("publicKey") or "")
        signature = str(wallet.get("signature") or "").strip()
        if not public_key or not position_id or not expected_quantity.is_finite() or expected_quantity <= 0:
            return False
        raw_amount = Decimal(str(balance.get("rawAmount", "NaN")))
        decimals = balance.get("decimals")
        amount = Decimal(str(balance.get("amount", "NaN")))
        if (
            not raw_amount.is_finite() or raw_amount != 0
            or not amount.is_finite() or amount != 0
            or not isinstance(decimals, int) or isinstance(decimals, bool)
            or decimals < 0 or decimals > 18
        ):
            return False

        # A signature-bearing failed SELL needs explicit on-chain error proof.
        # A missing signature means no transaction signature was persisted;
        # the SQL RPC still checks for fills, newer sells and pending orders.
        chain_failure_verified = False
        if signature:
            transaction = await _solana_rpc_call(
                "getTransaction",
                [signature, {
                    "encoding": "json",
                    "commitment": "confirmed",
                    "maxSupportedTransactionVersion": 0,
                }],
            )
            meta = transaction.get("meta") if isinstance(transaction, dict) else None
            if not isinstance(meta, dict) or "err" not in meta or meta.get("err") is None:
                return False
            chain_failure_verified = True

        # Re-check the full owner balance, never a missing canonical ATA alone.
        second_balance = await get_wallet_token_balance(public_key, mint)
        if (
            not isinstance(second_balance, dict)
            or str(second_balance.get("rawAmount", "")) != "0"
            or second_balance.get("decimals") != decimals
            or second_balance.get("balanceScope") == "canonical_positive_lower_bound"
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
                "p_chain_failure_verified": chain_failure_verified,
            },
        )
        closed = isinstance(result, dict) and result.get("closed") is True
        log.info(
            "[Sniper] Failed SELL zero-balance reconciliation order=%s mint=%s closed=%s reason=%s",
            order_id, mint, closed,
            result.get("reason") if isinstance(result, dict) else "invalid_response",
        )
        return closed
    except (Exception, InvalidOperation, TypeError, ValueError) as exc:
        log.warning(
            "[Sniper] Failed SELL zero-balance reconciliation unavailable order=%s mint=%s (%s)",
            order_id, mint, type(exc).__name__,
        )
        return False


async def _verified_retryable_exit_balance(
    supabase_request: Callable[..., Awaitable[Any]],
    order_id: str,
    mint: str,
    *,
    retry_gate_authorized: bool = False,
    position_id: str | None = None,
    expected_quantity: Decimal | None = None,
) -> bool:
    """Resume only a terminal SELL whose signature agrees with its DB status."""
    try:
        if not retry_gate_authorized:
            allowed = await supabase_request(
                "POST", "rpc/sniper_live_exit_retry_allowed",
                payload={"p_order_id": order_id, "p_cooldown_seconds": 30},
            )
            if allowed is not True:
                log.info(
                    "[Sniper] Live exit retry gate blocked order=%s mint=%s",
                    order_id, mint,
                )
                return False
        wallet = await supabase_request(
            "POST", "rpc/sniper_live_order_wallet_get",
            payload={"p_order_id": order_id},
        )
        if (
            not isinstance(wallet, dict)
            or not wallet.get("publicKey")
            or wallet.get("orderStatus") != "failed"
            or "signature" not in wallet
        ):
            return False
        order_status = str(wallet.get("orderStatus"))
        signature = str(wallet.get("signature") or "").strip()
        if signature and not await _signed_sell_chain_status_allows_retry(
            signature, order_status
        ):
            log.info(
                "[Sniper] Live exit retry held by signature reconciliation order=%s mint=%s status=%s",
                order_id, mint, order_status,
            )
            return False
        if order_status == "confirmed" and not signature:
            return False
        balance = await _positive_live_sell_balance(str(wallet["publicKey"]), mint)
        amount = Decimal(str(balance.get("amount", "NaN"))) if isinstance(balance, dict) else Decimal("NaN")
        if not amount.is_finite() or amount < 0:
            log.warning(
                "[Sniper] Live exit retry token balance invalid order=%s mint=%s",
                order_id, mint,
            )
            return False
        if amount <= 0:
            log.info(
                "[Sniper] Live exit retry has zero token balance order=%s mint=%s",
                order_id, mint,
            )
            if position_id and expected_quantity is not None:
                await _reconcile_failed_sell_external_zero_balance(
                    supabase_request,
                    wallet=wallet,
                    balance=balance,
                    position_id=position_id,
                    order_id=order_id,
                    mint=mint,
                    expected_quantity=expected_quantity,
                )
            return False
        log.info(
            "[Sniper] Live exit retry token balance verified order=%s mint=%s amount=%s",
            order_id, mint, str(amount),
        )
        return True
    except (Exception, InvalidOperation) as exc:
        log.warning(
            "Retryable Live exit verification failed mint=%s (%s)",
            mint, type(exc).__name__,
        )
        return False


async def _verified_confirmed_sell_wallet_balance(
    supabase_request: Callable[..., Awaitable[Any]],
    order_id: str,
    mint: str,
    *, allow_positive_ata_fallback: bool = False,
) -> Decimal | None:
    """Verify the signed fill; only retry callers may use a positive lower bound."""
    try:
        wallet = await supabase_request(
            "POST", "rpc/sniper_live_order_wallet_get",
            payload={"p_order_id": order_id},
        )
        if not isinstance(wallet, dict):
            log.warning(
                "[Sniper] Confirmed SELL recovery blocked order=%s mint=%s reason=wallet_lookup_invalid",
                order_id, mint,
            )
            return None
        if not wallet.get("publicKey"):
            log.warning(
                "[Sniper] Confirmed SELL recovery blocked order=%s mint=%s reason=wallet_key_missing",
                order_id, mint,
            )
            return None
        if wallet.get("orderStatus") != "confirmed":
            log.info(
                "[Sniper] Confirmed SELL recovery blocked order=%s mint=%s reason=order_not_confirmed status=%s",
                order_id, mint, wallet.get("orderStatus"),
            )
            return None
        if wallet.get("hasFill") is not True:
            log.info(
                "[Sniper] Confirmed SELL recovery blocked order=%s mint=%s reason=fill_not_applied",
                order_id, mint,
            )
            return None
        signature = str(wallet.get("signature") or "").strip()
        if not signature:
            log.info(
                "[Sniper] Confirmed SELL recovery blocked order=%s mint=%s reason=signature_missing",
                order_id, mint,
            )
            return None
        if not await _signed_sell_chain_status_allows_retry(signature, "confirmed"):
            log.warning(
                "[Sniper] Confirmed SELL recovery blocked order=%s mint=%s reason=chain_confirmation_mismatch",
                order_id, mint,
            )
            return None
        reader = _positive_live_sell_balance if allow_positive_ata_fallback else get_wallet_token_balance
        balance = await reader(str(wallet["publicKey"]), mint)
        amount = Decimal(str(balance.get("amount", "NaN"))) if isinstance(balance, dict) else Decimal("NaN")
        if not amount.is_finite() or amount < 0:
            log.warning(
                "[Sniper] Confirmed SELL recovery blocked order=%s mint=%s reason=wallet_balance_invalid",
                order_id, mint,
            )
            return None
        log.info(
            "[Sniper] Confirmed SELL recovery balance order=%s mint=%s amount=%s",
            order_id, mint, str(amount),
        )
        return amount
    except (Exception, InvalidOperation) as exc:
        log.warning(
            "Confirmed SELL wallet reconciliation unavailable order=%s (%s)",
            order_id, type(exc).__name__,
        )
        return None


async def _reconcile_confirmed_sell_zero_balance(
    supabase_request: Callable[..., Awaitable[Any]],
    *,
    position_id: str,
    order_id: str,
    mint: str,
    expected_quantity: Decimal,
) -> bool:
    """Close only after confirmed SELL/fill, signature proof and exact raw zero balance."""
    try:
        wallet = await supabase_request(
            "POST", "rpc/sniper_live_order_wallet_get",
            payload={"p_order_id": order_id},
        )
        if (
            not isinstance(wallet, dict)
            or not wallet.get("publicKey")
            or wallet.get("orderStatus") != "confirmed"
            or wallet.get("hasFill") is not True
        ):
            log.info(
                "[Sniper] Confirmed SELL zero-balance close held order=%s mint=%s reason=order_or_fill_unverified",
                order_id, mint,
            )
            return False
        signature = str(wallet.get("signature") or "").strip()
        if not signature or not await _signed_sell_chain_status_allows_retry(signature, "confirmed"):
            log.warning(
                "[Sniper] Confirmed SELL zero-balance close held order=%s mint=%s reason=chain_confirmation_mismatch",
                order_id, mint,
            )
            return False
        balance = await get_wallet_token_balance(str(wallet["publicKey"]), mint)
        if not isinstance(balance, dict):
            return False
        raw_amount = Decimal(str(balance.get("rawAmount", "NaN")))
        decimals = int(balance.get("decimals", -1))
        amount = Decimal(str(balance.get("amount", "NaN")))
        if (
            not raw_amount.is_finite() or raw_amount != 0
            or not amount.is_finite() or amount != 0
            or decimals < 0 or decimals > 18
        ):
            log.info(
                "[Sniper] Confirmed SELL zero-balance close held order=%s mint=%s reason=wallet_not_exact_zero raw=%s amount=%s",
                order_id, mint, str(raw_amount), str(amount),
            )
            return False
        result = await supabase_request(
            "POST", "rpc/sniper_live_position_close_confirmed_zero_balance",
            payload={
                "p_position_id": position_id,
                "p_order_id": order_id,
                "p_expected_quantity": str(expected_quantity),
                "p_observed_raw_amount": "0",
                "p_observed_decimals": decimals,
                "p_signature": signature,
            },
        )
        closed = isinstance(result, dict) and result.get("closed") is True
        log.info(
            "[Sniper] Confirmed SELL zero-balance reconciliation order=%s mint=%s closed=%s result=%s",
            order_id, mint, closed, result.get("reason") if isinstance(result, dict) else "invalid_response",
        )
        return closed
    except (Exception, InvalidOperation, TypeError, ValueError) as exc:
        log.warning(
            "[Sniper] Confirmed SELL zero-balance reconciliation failed order=%s mint=%s (%s)",
            order_id, mint, type(exc).__name__,
        )
        return False


async def _verified_expired_unknown_sell_for_position(
    supabase_request: Callable[..., Awaitable[Any]],
    *,
    telegram_id: int,
    mint: str,
) -> bool:
    """Recover an old unknown SELL even if the position row lost its exit-order link."""
    key = (telegram_id, mint)
    now_monotonic = time.monotonic()
    if now_monotonic - _EXPIRED_UNKNOWN_SELL_MINT_CHECKS.get(key, 0.0) < 15.0:
        return False
    _EXPIRED_UNKNOWN_SELL_MINT_CHECKS[key] = now_monotonic
    try:
        unknown_rows = await supabase_request(
            "POST", "rpc/sniper_live_unknown_orders", payload={}
        )
        candidates = [
            item for item in unknown_rows
            if isinstance(item, dict)
            and str(item.get("side") or "").lower() == "sell"
            and str(item.get("mint") or "") == mint
            and int(item.get("telegram_id") or 0) == telegram_id
        ] if isinstance(unknown_rows, list) else []
        candidates.sort(
            key=lambda item: _parse_datetime(item.get("created_at")) or datetime.min.replace(tzinfo=timezone.utc)
        )
        for order in candidates:
            order_id = str(order.get("order_id") or "")
            created_at = _parse_datetime(order.get("created_at"))
            if not order_id or created_at is None:
                continue
            age_seconds = (datetime.now(timezone.utc) - created_at).total_seconds()
            if age_seconds < 180:
                continue
            wallet = await supabase_request(
                "POST", "rpc/sniper_live_order_wallet_get",
                payload={"p_order_id": order_id},
            )
            if (
                not isinstance(wallet, dict)
                or not wallet.get("publicKey")
                or wallet.get("orderStatus") != "unknown"
                or "signature" not in wallet
                or not await _signed_sell_chain_status_allows_retry(
                    str(wallet.get("signature") or "").strip(), "unknown"
                )
            ):
                continue
            balance = await get_wallet_token_balance(str(wallet["publicKey"]), mint)
            amount = Decimal(str(balance.get("amount", "0"))) if isinstance(balance, dict) else Decimal("0")
            if amount.is_finite() and amount > 0:
                log.info(
                    "[Sniper] Expired unknown SELL recovery armed mint=%s order=%s age_s=%s balance=%s",
                    mint, order_id, int(age_seconds), str(amount),
                )
                return True
        return False
    except (Exception, InvalidOperation) as exc:
        log.warning(
            "Expired unknown SELL recovery lookup failed mint=%s (%s)",
            mint, type(exc).__name__,
        )
        return False


async def _expire_verified_stale_unknown_sells_for_mint(
    supabase_request: Callable[..., Awaitable[Any]],
    *,
    telegram_id: int,
    mint: str,
    expected_quantity: Decimal,
    unknown_sell_orders: list[dict] | None,
) -> list[str]:
    """Clear only old unknown SELLs proven not to have landed and with unchanged token balance."""
    expired_order_ids: list[str] = []
    current = datetime.now(timezone.utc)
    candidates = [
        item for item in (unknown_sell_orders or [])
        if isinstance(item, dict)
        and str(item.get("side") or "").lower() == "sell"
        and str(item.get("mint") or "") == mint
        and int(item.get("telegram_id") or 0) == telegram_id
        and item.get("order_id")
    ]
    candidates.sort(
        key=lambda item: _parse_datetime(item.get("created_at"))
        or datetime.min.replace(tzinfo=timezone.utc)
    )
    for item in candidates:
        order_id = str(item["order_id"])
        created_at = _parse_datetime(item.get("created_at"))
        if created_at is None:
            continue
        age_seconds = (current - created_at).total_seconds()
        if age_seconds < 180:
            continue

        try:
            allowed = await supabase_request(
                "POST", "rpc/sniper_live_exit_retry_allowed",
                payload={"p_order_id": order_id, "p_cooldown_seconds": 30},
            )
            if allowed is not True:
                continue
            wallet = await supabase_request(
                "POST", "rpc/sniper_live_order_wallet_get",
                payload={"p_order_id": order_id},
            )
            if (
                not isinstance(wallet, dict)
                or not wallet.get("publicKey")
                or wallet.get("orderStatus") != "unknown"
                or "signature" not in wallet
                or not await _signed_sell_chain_status_allows_retry(
                    str(wallet.get("signature") or "").strip(), "unknown"
                )
            ):
                continue
            balance = await get_wallet_token_balance(str(wallet["publicKey"]), mint)
            amount = Decimal(str(balance.get("amount", "0"))) if isinstance(balance, dict) else Decimal("0")
            tolerance = Decimal("0.000001")
            if not amount.is_finite() or amount <= 0 or amount + tolerance < expected_quantity:
                log.info(
                    "[Sniper] Keeping unknown SELL for reconciliation order=%s mint=%s wallet_balance=%s position_quantity=%s",
                    order_id, mint, str(amount), str(expected_quantity),
                )
                continue
            transition = await supabase_request(
                "POST", "rpc/sniper_live_order_transition",
                payload={
                    "p_order_id": order_id,
                    "p_status": "failed",
                    "p_error_code": "expired_unknown_sell_recovered",
                },
            )
            if isinstance(transition, dict) and transition.get("status") == "failed":
                expired_order_ids.append(order_id)
                log.info(
                    "[Sniper] Expired unknown SELL cleared order=%s mint=%s age_s=%s signature_present=%s",
                    order_id, mint, int(age_seconds), bool(wallet.get("signature")),
                )
        except (Exception, InvalidOperation) as exc:
            log.warning(
                "Expired unknown SELL verification failed order=%s (%s)",
                order_id, type(exc).__name__,
            )
    return expired_order_ids


# Fresh positions must not wait behind a long list of old, unquotable tokens.
# The stale retry budget limits only routine stale preflight attempts; explicit
# flash-dump exits remain urgent. No position is parked or dropped.
LIVE_STALE_EXIT_PREFLIGHTS_PER_SWEEP = 2


def _live_mark_is_fresh(row: dict, current: datetime) -> bool:
    mark_at = _parse_datetime(row.get("last_mark_at"))
    return mark_at is not None and 0 <= (current - mark_at).total_seconds() <= 90


def _dex_idle_exit_due(row: dict, current: datetime) -> bool:
    """A stale or missing quote is not evidence of DEX stagnation."""
    if row.get("execution_route") != "jupiter":
        return False
    try:
        idle = int(row.get("idle_exit_seconds") or 0)
        mark = _parse_datetime(row.get("last_mark_at"))
        opened = _parse_datetime(row.get("opened_at"))
        moved = _parse_datetime(row.get("last_movement_at")) or opened
        if idle <= 0 or mark is None or moved is None:
            return False
        if opened is not None:
            moved = max(opened, moved)
        return 0 <= (current-mark).total_seconds() <= 20 and (current-moved).total_seconds() >= idle
    except (TypeError, ValueError, OverflowError):
        return False


def _stagnant_momentum_decision(stats: dict | None) -> str:
    """Return hold, accelerate, or neutral from a 30s real-trade snapshot."""
    if not isinstance(stats, dict):
        return "neutral"
    try:
        buys = int(stats.get("buy_count") or 0)
        buyers = int(stats.get("unique_buyers") or 0)
        sells = int(stats.get("sell_count") or 0)
        buy_sol = float(stats.get("buy_sol") or 0)
        sell_sol = float(stats.get("sell_sol") or 0)
        first = float(stats.get("first_price_sol") or 0)
        last = float(stats.get("last_price_sol") or 0)
        values = (buy_sol, sell_sol, first, last)
        if not all(math.isfinite(value) for value in values):
            return "neutral"
    except (TypeError, ValueError, OverflowError):
        return "neutral"
    # Require at least two independent buyers and materially positive flow.
    if (buyers >= 2 and buys > sells and buy_sol >= max(sell_sol * 1.25, 0.000001)
            and first > 0 and last >= first * 0.98):
        return "hold"
    # Accelerate only on a clear sell imbalance plus a measurable price decline.
    if (sells >= 2 and sells > buys and sell_sol >= max(buy_sol * 1.20, 0.000001)
            and first > 0 and last <= first * 0.98):
        return "accelerate"
    return "neutral"


def _stagnant_exit_reason(stats: dict | None, *, idle_age_seconds: float) -> str | None:
    decision = _stagnant_momentum_decision(stats)
    if decision == "hold" and idle_age_seconds < 60:
        return None
    if decision == "accelerate":
        return "stagnant_negative_flow"
    return "stagnant"


def _early_weak_flow_candidate(row: dict, now: datetime) -> bool:
    """Eligibility only: no timer-only or hidden percentage stop."""
    if str(row.get("execution_route") or "") not in {
        "", "pump", "pumpportal", "first_launch_pumpportal", "jupiter", "boost_listing"
    }:
        return False
    if str(row.get("mint") or "") == "6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump":
        return False
    try:
        opened_at = _parse_datetime(row.get("opened_at"))
        mark_at = _parse_datetime(row.get("last_mark_at"))
        peak = float(row.get("peak_net_pnl_pct") or 0)
        net = float(row.get("net_pnl_pct"))
        # The RPC's entire 30-second real-trade window must follow entry.
        return bool(opened_at and (now - opened_at).total_seconds() >= 30
                    and math.isfinite(peak) and math.isfinite(net)
                    and max(peak, net) < 5 and net <= 0
                    and mark_at is not None and mark_at >= opened_at
                    and 0 <= (now - mark_at).total_seconds() <= 10)
    except (TypeError, ValueError, OverflowError):
        return False


def _early_weak_flow_exit(row: dict, now: datetime, stats: dict | None) -> bool:
    return _early_weak_flow_candidate(row, now) and _stagnant_momentum_decision(stats) == "accelerate"


def _live_price_exit_reason(row: dict, *, stage: int, staged: bool) -> str | None:
    """Pure price-trigger evaluation, also used under the position lock."""
    net_pct = float(row.get("net_pnl_pct"))
    take_profit = float(row.get("take_profit_pct") or 0)
    stop_loss = float(row.get("stop_loss_pct") or 0)
    max_slippage_bps = int(row.get("max_slippage_bps") or 0)
    peak = max(float(row.get("peak_net_pnl_pct") or 0), net_pct)
    trailing = float(row.get("trailing_distance_pct") or 0)
    if not all(math.isfinite(x) for x in (net_pct, take_profit, stop_loss, peak, trailing)):
        return None
    route = str(row.get("execution_route") or "")
    attribution = row.get("source_attribution")
    is_prelaunch = (
        str(row.get("history_entry_strategy") or "") == "pre_launch_entry"
        or (isinstance(attribution, dict)
            and str(attribution.get("strategy") or "") == "pre_launch_entry")
    )
    # Pre-Launch gets the staged profit-protection policy by default: its
    # historical failure mode is giving back large unrealized peaks. Other
    # strategies remain behind the existing explicit experiment switch.
    # The active snapshot may omit the transport field; strategy identity,
    # not the transport, enables the already-defined Pre-Launch policy.
    runner_route_supported = route in {
        "jupiter", "pump", "pumpportal", "first_launch_pumpportal", "boost_listing",
    }
    if (staged and (is_prelaunch or (experimental_runner_enabled() and runner_route_supported))
            and (route != "jupiter" or take_profit > 0)):
        hard_stop = (stop_loss if route == "jupiter" else
                     _effective_stop_loss_trigger_pct(stop_loss, max_slippage_bps)) if stop_loss > 0 else 0.0
        return runner_price_exit_reason(
            net_pct=net_pct, peak=peak, take_profit=take_profit,
            hard_stop=hard_stop, trailing=trailing, route=route, stage=stage,
            mark_price=row.get("last_mark_price"), peak_mark_price=row.get("peak_mark_price"),
            entry_price=row.get("entry_price"),
        )
    if row.get("execution_route") == "jupiter":
        if stop_loss > 0 and net_pct <= -stop_loss:
            return "stop"
        if take_profit > 0 and net_pct >= take_profit:
            return "take_profit"
        # Jupiter previously had no recovery path when a qualified TP mark
        # retraced before the SELL was confirmed. Do not wait for the hard SL.
        if take_profit > 0 and peak >= take_profit and net_pct <= max(0.0, take_profit - 5.0, peak - 8.0):
            return "profit_lock"
        return None
    if stop_loss > 0 and net_pct <= -_effective_stop_loss_trigger_pct(stop_loss, max_slippage_bps):
        return "stop"
    # Use the configured take-profit on Pump/First Launch too. The existing
    # durable 30%/60% partial-fill stages remain unchanged.
    first_target = take_profit if take_profit > 0 else 15.0
    second_target = max(25.0, first_target + 10.0)
    if staged and stage == 0 and net_pct >= first_target:
        return "take_profit_stage_1"
    if staged and stage == 1 and net_pct >= second_target:
        return "take_profit_stage_2"
    if staged and stage < 2 and peak >= first_target:
        # Do not wait for both partial fills if the recorded gain has already
        # retraced. Normal 15%/25% stages above retain priority while the
        # current executable mark still qualifies. This guard also covers a
        # missed/failed first partial and the remainder after stage one.
        retrace = max(8.0, min(10.0, trailing or 9.0))
        if net_pct <= max(0.0, first_target - 5.0, peak - retrace):
            return "profit_lock"
    if staged and stage >= 2 and peak >= second_target:
        # The legacy staged exit needs the same price-based correction.
        # Keep the net profit floor and fallback for an older database.
        base_distance = max(8.0, min(10.0, trailing or 9.0))
        retraced = relative_runner_retraced(
            mark_price=row.get("last_mark_price"), peak_mark_price=row.get("peak_mark_price"),
            entry_price=row.get("entry_price"), base_distance=base_distance,
        )
        if retraced is None:
            distance = max(base_distance, min(40.0, 0.20 * peak))
            retraced = net_pct <= peak - distance
        if net_pct <= first_target or retraced:
            return "trailing_profit_exit"
    if not staged and take_profit > 0:
        if net_pct >= take_profit:
            return "take_profit"
        if peak >= take_profit and net_pct <= max(take_profit - 5.0, peak - 5.0):
            return "profit_lock"
    return None


_LIVE_PRICE_EXIT_REASONS = {
    "stop", "take_profit", "profit_lock", "take_profit_stage_1",
    "take_profit_stage_2", "trailing_profit_exit",
}


def _staged_exit_target_quantity(row: dict, quantity: Decimal, stage: int) -> Decimal:
    """Target 30%/60% cumulative disposal, not 30% again after a lost ACK."""
    try:
        original = Decimal(str(row.get("entry_token_amount") or "0"))
    except (InvalidOperation, TypeError, ValueError):
        original = Decimal("0")
    if original.is_finite() and original >= quantity and original > 0:
        retained = original * (Decimal("0.70") if stage == 0 else Decimal("0.40"))
        amount = max(Decimal("0"), quantity - retained)
    else:
        amount = quantity * (Decimal("0.30") if stage == 0 else Decimal(3) / Decimal(7))
    return amount.quantize(Decimal("0.000000001"), rounding=ROUND_DOWN)


def _duplicate_name_group_key(row: dict) -> tuple[int, str] | None:
    """Group open positions by account + normalized ticker/name, never by mint."""
    if not isinstance(row, dict):
        return None
    try:
        account = int(row.get("telegram_id") or 0)
    except (TypeError, ValueError):
        return None
    label = row.get("token_symbol") or row.get("token_name") or row.get("history_token_name")
    normalized = re.sub(r"[^A-Z0-9]+", "", str(label or "").upper())
    if account <= 0 or len(normalized) < 2:
        return None
    return account, normalized


def _duplicate_name_group_counts(rows: list) -> dict[tuple[int, str], int]:
    """Count distinct mints sharing a token label within one account."""
    grouped: dict[tuple[int, str], set[str]] = {}
    for row in rows if isinstance(rows, list) else []:
        key = _duplicate_name_group_key(row)
        mint = str(row.get("mint") or "") if isinstance(row, dict) else ""
        if key is not None and mint:
            grouped.setdefault(key, set()).add(mint)
    return {key: len(mints) for key, mints in grouped.items() if len(mints) >= 2}


def _duplicate_name_stagnant_priority(row: dict, current: datetime,
                                      group_counts: dict[tuple[int, str], int]) -> bool:
    """Promote only a non-growing duplicate-label position whose existing idle timer is due."""
    key = _duplicate_name_group_key(row)
    if key is None or group_counts.get(key, 0) < 2 or not _live_mark_is_fresh(row, current):
        return False
    try:
        net = float(row.get("net_pnl_pct"))
        peak = float(row.get("peak_net_pnl_pct") or 0)
        idle_seconds = int(row.get("idle_exit_seconds") or 0)
    except (TypeError, ValueError, OverflowError):
        return False
    moved_at = _parse_datetime(row.get("last_movement_at")) or _parse_datetime(row.get("opened_at"))
    return bool(
        math.isfinite(net) and math.isfinite(peak)
        and net <= 0 and peak < 5
        and idle_seconds > 0 and moved_at is not None
        and current >= moved_at + timedelta(seconds=idle_seconds)
    )


def _emergency_exit_reason(row, flash_dump_mints, position_risks=None):
    """Apply detailed risk to every route; keep legacy mint-only scope unchanged."""
    risk = (position_risks or {}).get(str(row.get("position_id") or ""))
    if risk in {"vertical_reversal", "flash_dump"}:
        return risk
    if row.get("execution_route") != "jupiter" and str(row.get("mint") or "") in flash_dump_mints:
        return "flash_dump"
    return None


async def _live_exit_risk_snapshot(supabase_request):
    """One batch RPC; retain compatibility with the previous no-arg function."""
    try:
        rows = await supabase_request(
            "POST", "rpc/sniper_live_flash_dump_mints", payload={"p_details": True},
        )
    except Exception:
        rows = await supabase_request("POST", "rpc/sniper_live_flash_dump_mints", payload={})
    legacy_mints, position_risks = set(), {}
    if isinstance(rows, list):
        for item in rows:
            if not isinstance(item, dict):
                continue
            position_id = str(item.get("position_id") or "")
            reason = item.get("reason")
            if position_id and reason in {"flash_dump", "vertical_reversal"}:
                position_risks[position_id] = reason
            elif not position_id and item.get("mint"):
                legacy_mints.add(str(item["mint"]))
    return legacy_mints, position_risks


def _live_exit_priority(row, current, flash_dump_mints, exit_stages, staged, stale_schedule, duplicate_name_counts=None, position_risks=None):
    """Risk exits then fresh opportunities, then round-robin stale recovery."""
    if not isinstance(row, dict):
        return (5, 0.0)
    if _emergency_exit_reason(row, flash_dump_mints, position_risks):
        return (0, 0.0)
    if _live_mark_is_fresh(row, current):
        try:
            reason = _live_price_exit_reason(
                row, stage=exit_stages.get(str(row.get("position_id") or ""), 0), staged=staged,
            )
        except (TypeError, ValueError, OverflowError):
            reason = None
        if reason in {"stop", "profit_lock", "trailing_profit_exit"}:
            return (1, 0.0)
        if _duplicate_name_stagnant_priority(row, current, duplicate_name_counts or {}):
            return (2, -1.0)
        return (2 if reason or _dex_idle_exit_due(row, current) else 3, 0.0)
    return (4, stale_schedule.get(str(row.get("position_id") or ""), 0.0))


async def _run_priority_live_sell(supabase_request, *, emergency=False, **kwargs):
    """Promote confirmed flash-dump exits above ordinary SELL and BUY traffic."""
    priority_context = getattr(supabase_request, "priority_context", None)
    if callable(priority_context) and not inspect.iscoroutinefunction(priority_context):
        async with priority_context("emergency_sell" if emergency else "sell"):
            return await _submit_live_sell_in_chunks(supabase_request, **kwargs)
    return await _submit_live_sell_in_chunks(supabase_request, **kwargs)


async def process_live_exit_positions(
    supabase_request: Callable[..., Awaitable[Any]],
    *,
    submit_order: Callable[..., Awaitable[dict]] = submit_live_order,
    now: datetime | None = None,
    limit: int = 50,
    simulate_sell: Callable[..., Awaitable[dict]] = simulate_pumpportal_sell,
    unknown_sell_orders: list[dict] | None = None,
    stale_probe_schedule: dict[str, float] | None = None,
    position_snapshot_rpc: str = "rpc/sniper_live_open_positions_v3",
    inflight_sells: dict[tuple[int, str], asyncio.Task] | None = None,
) -> dict:
    # Never auto-park an open position after a failed SELL. Failed orders are
    # terminal and can be retried after a fresh chain-balance + quote preflight.
    # In-flight/unknown sells remain guarded separately to prevent double-selling.

    # Do not keep rebuilding SELL transactions while an earlier sell is still
    # prepared/broadcasting/submitted/unknown or a confirmed fill is awaiting accounting.
    busy_at_snapshot = set(inflight_sells) if inflight_sells is not None else set()
    blocked_mints = set()
    try:
        blocked_rows = await supabase_request(
            "POST", "rpc/sniper_live_sell_blocked_mints", payload={}
        )
        if isinstance(blocked_rows, list):
            blocked_mints = {
                (int(item.get("telegram_id") or 0), str(item.get("mint") or ""))
                for item in blocked_rows
                if isinstance(item, dict) and item.get("mint")
            }
    except Exception as exc:
        log.warning("[Sniper] Pending SELL guard lookup unavailable (%s)", type(exc).__name__)

    # Do not move unresolved positions to "parked": reconcile the transaction,
    # then retry the exit when it is safe. Parking used to hide positions from
    # the automatic exit worker and could strand profitable assets.

    rows = await supabase_request("POST", position_snapshot_rpc, payload={})
    async def _load_strategies():
        if not isinstance(rows, list) or not rows:
            return
        try:
            strategy_rows = await supabase_request(
                "POST", "rpc/sniper_live_position_entry_strategies", payload={},
            )
            strategies = {
                str(item.get("position_id")): str(item.get("entry_strategy") or "")
                for item in strategy_rows
                if isinstance(item, dict) and item.get("position_id")
            } if isinstance(strategy_rows, list) else {}
            for position in rows:
                if isinstance(position, dict) and not position.get("history_entry_strategy"):
                    strategy = strategies.get(str(position.get("position_id") or ""))
                    if strategy:
                        position["history_entry_strategy"] = strategy
        except Exception as strategy_exc:
            log.warning(
                "[Sniper] Position entry-strategy snapshot unavailable; using legacy exit policy (%s)",
                type(strategy_exc).__name__,
            )
    async def _load_stages():
        staged_exit_state_available = False
        exit_stages = {}
        try:
            stage_rows = await supabase_request("POST", "rpc/sniper_live_position_exit_stages", payload={})
            if isinstance(stage_rows, list):
                exit_stages = {
                    str(item.get("position_id")): int(item.get("exit_stage") or 0)
                    for item in stage_rows
                    if isinstance(item, dict) and item.get("position_id")
                }
                staged_exit_state_available = True
        except Exception as exc:
            # Keep the existing exit policy active until the staged-exit migration
            # is deployed. Never attempt staged partial sells without durable state.
            log.warning("[Sniper] Staged exit state unavailable; using legacy exit policy (%s)", type(exc).__name__)
        return staged_exit_state_available, exit_stages
    # Both read-only snapshots are taken AFTER rows (stage/quantity ordering
    # matters) but neither needs to wait for the other.
    _, (staged_exit_state_available, exit_stages), (flash_dump_mints, position_risks) = await asyncio.gather(
        _load_strategies(), _load_stages(), _live_exit_risk_snapshot(supabase_request),
    )
    # One bounded batch query per sweep, only for positions whose idle timer is due.
    momentum_mints = []
    momentum_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    for candidate in rows if isinstance(rows, list) else []:
        if not isinstance(candidate, dict):
            continue
        candidate_mint = str(candidate.get("mint") or "")
        if not candidate_mint or _emergency_exit_reason(candidate, flash_dump_mints, position_risks):
            continue
        try:
            idle_seconds = int(candidate.get("idle_exit_seconds") or 0)
            moved_at = _parse_datetime(candidate.get("last_movement_at")) or _parse_datetime(candidate.get("opened_at"))
            if (_early_weak_flow_candidate(candidate, momentum_now)
                    or (idle_seconds > 0 and moved_at
                        and momentum_now >= moved_at + timedelta(seconds=idle_seconds))):
                momentum_mints.append(candidate_mint)
        except (TypeError, ValueError, OverflowError):
            continue
    momentum_mints = sorted(set(momentum_mints))[:100]
    async def _load_momentum():
        if not momentum_mints:
            return {}
        try:
            momentum_rows = await supabase_request(
                "POST", "rpc/sniper_live_exit_momentum",
                payload={"p_mints": momentum_mints},
            )
            if isinstance(momentum_rows, list):
                return {
                    str(item.get("mint") or ""): item
                    for item in momentum_rows if isinstance(item, dict) and item.get("mint")
                }
        except Exception as exc:
            log.warning("[Sniper] Stagnant momentum snapshot unavailable; preserving timer policy (%s)", type(exc).__name__)
        return {}
    if not isinstance(rows, list):
        return {"checked": 0, "triggered": 0, "stale": 0, "errors": 1}
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    stale_schedule = stale_probe_schedule if stale_probe_schedule is not None else {}
    active_ids = {str(row.get("position_id") or "") for row in rows if isinstance(row, dict)}
    for position_id in list(stale_schedule):
        if position_id not in active_ids:
            stale_schedule.pop(position_id, None)
    duplicate_name_counts = _duplicate_name_group_counts(rows)
    ordered_rows = sorted(rows, key=lambda row: _live_exit_priority(
        row, current, flash_dump_mints, exit_stages, staged_exit_state_available,
        stale_schedule, duplicate_name_counts, position_risks,
    ))
    checked = triggered = stale = errors = stale_probes = stale_deferred = changed_signal = 0
    dispatched = execution_deferred = 0
    momentum_task = asyncio.create_task(_load_momentum()) if momentum_mints else None
    started_at = time.monotonic()
    async def _check_position(row):
        nonlocal checked, stale, errors, stale_probes, stale_deferred, dispatched, execution_deferred
        if not isinstance(row, dict):
            return
        checked += 1
        try:
            current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
            mark_is_fresh = _live_mark_is_fresh(row, current)
            if not mark_is_fresh:
                stale += 1

            quantity = float(row.get("quantity") or 0)
            if quantity <= 0:
                return
            telegram_id = int(row.get("telegram_id") or 0)
            if telegram_id <= 0:
                errors += 1
                return
            mint_for_recovery = str(row.get("mint") or "")
            if inflight_sells is not None and (
                (telegram_id, mint_for_recovery) in busy_at_snapshot
                or (telegram_id, mint_for_recovery) in inflight_sells
            ):
                return
            if (telegram_id, mint_for_recovery) in blocked_mints:
                log.info(
                    "[Sniper] SELL already pending/reconciliation; holding position slot mint=%s telegram=%s",
                    mint_for_recovery, telegram_id,
                )
                return
            if _live_sell_preflight_cooldown_active(telegram_id, mint_for_recovery):
                return
            expired_unknown_ids = set(await _expire_verified_stale_unknown_sells_for_mint(
                supabase_request,
                telegram_id=telegram_id,
                mint=mint_for_recovery,
                expected_quantity=Decimal(str(row.get("quantity") or "0")),
                unknown_sell_orders=unknown_sell_orders,
            ))
            unresolved_unknown = [
                item for item in (unknown_sell_orders or [])
                if isinstance(item, dict)
                and str(item.get("side") or "").lower() == "sell"
                and str(item.get("mint") or "") == mint_for_recovery
                and int(item.get("telegram_id") or 0) == telegram_id
                and item.get("order_id")
                and str(item.get("order_id")) not in expired_unknown_ids
            ]
            if unresolved_unknown:
                log.info(
                    "[Sniper] Existing unknown SELL blocks new exit attempt mint=%s telegram=%s orders=%s",
                    mint_for_recovery, telegram_id,
                    [str(item.get("order_id")) for item in unresolved_unknown],
                )
                return
            # A confirmed risk signal is independent of a fresh valuation mark.
            # Vertical reversal is scoped to position_id, not every holder of the mint.
            reason = _emergency_exit_reason(row, flash_dump_mints, position_risks)
            if reason is None and mark_is_fresh:
                reason = _live_price_exit_reason(
                    row, stage=exit_stages.get(str(row.get("position_id") or ""), 0),
                    staged=staged_exit_state_available,
                )
                if reason == "stop" and row.get("execution_route") != "jupiter":
                    log.info("[Sniper] Stop-loss execution buffer applied mint=%s mark_pnl_pct=%s",
                             str(row.get("mint") or ""), row.get("net_pnl_pct"))
                flow = None
                if reason is None and momentum_task is not None and mint_for_recovery in momentum_mints:
                    flow = (await momentum_task).get(mint_for_recovery)
                if reason is None and _early_weak_flow_exit(row, current, flow):
                    reason = "stagnant_negative_flow"
                if reason is None:
                    if row.get("execution_route") == "jupiter":
                        if _dex_idle_exit_due(row, current):
                            moved_at = _parse_datetime(row.get("last_movement_at")) or _parse_datetime(row.get("opened_at"))
                            idle_age = max(0.0, (current - moved_at).total_seconds() - int(row.get("idle_exit_seconds") or 0)) if moved_at else 0.0
                            reason = _stagnant_exit_reason(flow, idle_age_seconds=idle_age)
                            if reason == "stagnant":
                                reason = "dex_stagnant"
                    else:
                        idle_seconds = int(row.get("idle_exit_seconds") or 0)
                        last_movement_at = _parse_datetime(row.get("last_movement_at")) or _parse_datetime(row.get("opened_at"))
                        if idle_seconds > 0 and last_movement_at and current >= last_movement_at + timedelta(seconds=idle_seconds):
                            idle_age = (current - last_movement_at).total_seconds() - idle_seconds
                            reason = _stagnant_exit_reason(flow, idle_age_seconds=idle_age)
                            if reason is None:
                                log.info("[Sniper] Stagnant exit deferred by positive trade flow mint=%s idle_age_s=%s",
                                         mint_for_recovery, int(idle_age))
            elif reason is None and row.get("execution_route") != "jupiter":
                # Missing/stale price must not disable the independent idle-exit
                # timer. SL/TP/trailing checks remain fail-closed without a fresh mark.
                idle_seconds = int(row.get("idle_exit_seconds") or 0)
                last_movement_at = _parse_datetime(row.get("last_movement_at")) or _parse_datetime(row.get("opened_at"))
                if idle_seconds > 0 and last_movement_at and current >= last_movement_at + timedelta(seconds=idle_seconds):
                    idle_age = (current - last_movement_at).total_seconds() - idle_seconds
                    flow = (await momentum_task).get(mint_for_recovery) if momentum_task is not None and mint_for_recovery in momentum_mints else None
                    reason = _stagnant_exit_reason(flow, idle_age_seconds=idle_age)
                    if reason is None:
                        log.info("[Sniper] Stale-mark stagnant exit deferred by positive trade flow mint=%s idle_age_s=%s",
                                 mint_for_recovery, int(idle_age))
            if reason is None and row.get("last_exit_status") != "confirmed":
                # A previous unknown SELL whose recent-blockhash window expired
                # is itself an outstanding exit intent. Reconcile its chain age
                # and current token balance, then resume the close even if the
                # market mark has since recovered above the original trigger.
                previous_exit_candidate = str(row.get("last_exit_order_id") or "")
                mint_for_recovery = str(row.get("mint") or "")
                recovered = False
                if previous_exit_candidate:
                    # Keep the position's own last-exit order authoritative:
                    # a failed 6024 order remains blocked by the database gate.
                    recovered = await _verified_retryable_exit_balance(
                        supabase_request, previous_exit_candidate, mint_for_recovery,
                        position_id=str(row.get("position_id") or ""),
                        expected_quantity=Decimal(str(row.get("quantity") or "0")),
                    )
                    # Age alone cannot prove a pending SELL failed. The
                    # reconciliation pass above must make it terminal first.
                else:
                    # Use the reconciler's already-fetched unknown SELL rows.
                    # This avoids racing its unknown_reconciled_at throttle and
                    # only matches the same owner + mint.
                    candidates = [
                        order for order in (unknown_sell_orders or [])
                        if isinstance(order, dict)
                        and str(order.get("side") or "").lower() == "sell"
                        and str(order.get("mint") or "") == mint_for_recovery
                        and int(order.get("telegram_id") or 0) == telegram_id
                        and order.get("order_id")
                    ]
                    candidates.sort(
                        key=lambda item: _parse_datetime(item.get("created_at"))
                        or datetime.min.replace(tzinfo=timezone.utc),
                        reverse=True,
                    )
                    recovered = False
                    if candidates:
                        candidate_id = str(candidates[0]["order_id"])
                        recovered = await _verified_retryable_exit_balance(
                            supabase_request, candidate_id, mint_for_recovery,
                            position_id=str(row.get("position_id") or ""),
                            expected_quantity=Decimal(str(row.get("quantity") or "0")),
                        )
                        if recovered:
                            log.info(
                                "[Sniper] Expired unknown SELL recovery armed mint=%s order=%s",
                                mint_for_recovery, candidate_id,
                            )

                if recovered:
                    reason = "expired_unknown_sell_recovery"
                elif previous_exit_candidate:
                    log.info(
                        "[Sniper] Expired SELL recovery deferred by retry/chain checks mint=%s order=%s",
                        mint_for_recovery, previous_exit_candidate,
                    )
            if reason is None:
                if row.get("last_exit_status") != "confirmed" and (str(row.get("last_exit_order_id") or "") or unknown_sell_orders):
                    matching = [
                        str(item.get("order_id") or "")
                        for item in (unknown_sell_orders or [])
                        if isinstance(item, dict)
                        and str(item.get("mint") or "") == str(row.get("mint") or "")
                        and int(item.get("telegram_id") or 0) == telegram_id
                    ]
                    log.info(
                        "[Sniper] Live exit recovery probe mint=%s telegram=%s last_exit=%s matching_unknown=%s",
                        str(row.get("mint") or ""), telegram_id,
                        str(row.get("last_exit_order_id") or "none"), matching,
                    )
                return
            position_id = str(row.get("position_id") or "")
            if not position_id or not mint_for_recovery:
                errors += 1
                return
            key = (telegram_id, mint_for_recovery)
            if inflight_sells is not None:
                # No waiting queue of expiring SELL decisions; another sweep
                # re-evaluates deferred positions from current marks.
                if key in inflight_sells or len(inflight_sells) >= LIVE_EXIT_POSITION_CONCURRENCY:
                    execution_deferred += 1
                    return
                if _live_sell_position_lock(*key).locked():
                    return
            if not mark_is_fresh and reason not in {"flash_dump", "vertical_reversal"}:
                if stale_probes >= LIVE_STALE_EXIT_PREFLIGHTS_PER_SWEEP:
                    stale_deferred += 1
                    return
                stale_probes += 1
                stale_schedule[position_id] = time.monotonic()
            detected_at = time.monotonic()
            if inflight_sells is None:
                # Synchronous callers (tests/manual batch) retain their result
                # semantics; the LIVE worker uses the persistent bounded lanes.
                await _execute_position(row, reason, telegram_id, detected_at)
            else:
                task = asyncio.create_task(_execute_position(row, reason, telegram_id, detected_at))
                inflight_sells[key] = task
                dispatched += 1

                def _done(completed, *, task_key=key):
                    if inflight_sells.get(task_key) is completed:
                        inflight_sells.pop(task_key, None)
                    if not completed.cancelled():
                        error = completed.exception()
                        if error is not None:
                            log.warning("[Sniper] SELL lane failed (%s)", type(error).__name__)

                task.add_done_callback(_done)
        except Exception as exc:
            errors += 1
            log.warning("[Sniper] Exit decision failed mint=%s (%s)", row.get("mint"), type(exc).__name__)

    async def _execute_position(row, reason, telegram_id, detected_at):
        nonlocal triggered, errors, changed_signal
        fresh_row = None
        try:
            position_id = str(row.get("position_id") or "")
            mint = str(row.get("mint") or "")
            if telegram_id <= 0 or not position_id or not mint:
                errors += 1
                return
            sell_lock = _live_sell_position_lock(telegram_id, mint)
            if sell_lock.locked():
                return
            async with sell_lock:
                # Re-read position and pending state under the per-mint lock.
                # This prevents concurrent sweeps from broadcasting stale chunks
                # after another worker has already confirmed a partial/full SELL.
                fresh_rows = await supabase_request(
                    "POST", position_snapshot_rpc, payload={}
                )
                if not isinstance(fresh_rows, list):
                    log.warning("[Sniper] SELL skipped: fresh position snapshot unavailable mint=%s", mint)
                    return
                fresh_row = next((
                    item for item in fresh_rows
                    if isinstance(item, dict)
                    and int(item.get("telegram_id") or 0) == telegram_id
                    and str(item.get("position_id") or "") == position_id
                    and str(item.get("mint") or "") == mint
                ), None)
                if fresh_row is None:
                    return
                # Preserve the strategy identity from the batch snapshot when
                # the locked position RPC omits attribution fields.
                if (not fresh_row.get("history_entry_strategy")
                        and row.get("history_entry_strategy")):
                    fresh_row["history_entry_strategy"] = row["history_entry_strategy"]
                fresh_quantity = Decimal(str(fresh_row.get("quantity") or "0"))
                if not fresh_quantity.is_finite() or fresh_quantity <= 0:
                    return
                if staged_exit_state_available and (
                    str(fresh_row.get("last_exit_order_id") or "") != str(row.get("last_exit_order_id") or "")
                ):
                    # A manual or independent exit changed the position since
                    # sorting. Read stage again before computing a sell target.
                    refreshed_stages = await supabase_request(
                        "POST", "rpc/sniper_live_position_exit_stages", payload={},
                    )
                    if not isinstance(refreshed_stages, list):
                        changed_signal += 1
                        return
                    stage_row = next((item for item in refreshed_stages
                                      if isinstance(item, dict) and str(item.get("position_id") or "") == position_id), None)
                    if stage_row is None:
                        changed_signal += 1
                        return
                    exit_stages[position_id] = int(stage_row.get("exit_stage") or 0)

                # The signal may have expired or reversed while earlier positions,
                # a wallet lock or the fresh snapshot were awaited. Only price-based
                # exits require revalidation; flash dump, idle and recovery stay active.
                if reason in _LIVE_PRICE_EXIT_REASONS:
                    fresh_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
                    if not _live_mark_is_fresh(fresh_row, fresh_now):
                        changed_signal += 1
                        return
                    fresh_reason = _live_price_exit_reason(
                        fresh_row, stage=exit_stages.get(position_id, 0),
                        staged=staged_exit_state_available,
                    )
                    if fresh_reason is None:
                        changed_signal += 1
                        return
                    reason = fresh_reason
                elif reason == "dex_stagnant":
                    fresh_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
                    # Revalidate using the same experimental stage state; a
                    # stale idle decision must never turn a partial into a full TP.
                    experimental = experimental_runner_enabled() and staged_exit_state_available
                    fresh_price_reason = (_live_price_exit_reason(
                        fresh_row, stage=exit_stages.get(position_id, 0) if experimental else 0,
                        staged=experimental,
                    ) if _live_mark_is_fresh(fresh_row, fresh_now) else None)
                    if fresh_price_reason:
                        reason = fresh_price_reason
                    elif not _dex_idle_exit_due(fresh_row, fresh_now):
                        changed_signal += 1
                        log.info(
                            "[Sniper] Exit signal expired before SELL mint=%s reason=dex_stagnant",
                            mint,
                        )
                        return
                elif reason == "stagnant_negative_flow":
                    # Never sell on an expired negative-flow snapshot. Re-read
                    # only this mint under the position lock, using retained tape.
                    fresh_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
                    try:
                        flow_rows = await supabase_request("POST", "rpc/sniper_live_exit_momentum",
                                                           payload={"p_mints": [mint]})
                    except Exception:
                        flow_rows = []
                    flow = next((x for x in flow_rows if isinstance(x, dict) and str(x.get("mint") or "") == mint), None) if isinstance(flow_rows, list) else None
                    moved_at = _parse_datetime(fresh_row.get("last_movement_at")) or _parse_datetime(fresh_row.get("opened_at"))
                    idle_seconds = int(fresh_row.get("idle_exit_seconds") or 0)
                    idle_due = bool(idle_seconds > 0 and moved_at and fresh_now >= moved_at + timedelta(seconds=idle_seconds))
                    if not (_early_weak_flow_exit(fresh_row, fresh_now, flow)
                            or (idle_due and _stagnant_momentum_decision(flow) == "accelerate")):
                        changed_signal += 1
                        return
                elif reason == "stagnant":
                    # The idle clock can advance/change while the worker waits
                    # for the per-mint lock and fresh DB snapshot. Never reuse
                    # the earlier snapshot's stagnant decision.
                    fresh_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
                    idle_seconds = int(fresh_row.get("idle_exit_seconds") or 0)
                    last_movement_at = (
                        _parse_datetime(fresh_row.get("last_movement_at"))
                        or _parse_datetime(fresh_row.get("opened_at"))
                    )
                    if (
                        fresh_row.get("execution_route") == "jupiter"
                        or idle_seconds <= 0
                        or last_movement_at is None
                        or fresh_now < last_movement_at + timedelta(seconds=idle_seconds)
                    ):
                        changed_signal += 1
                        log.info(
                            "[Sniper] Exit signal expired before SELL mint=%s reason=stagnant idle_seconds=%s",
                            mint, idle_seconds,
                        )
                        return
                elif reason in {"flash_dump", "vertical_reversal"}:
                    # Revalidate the same position under the SELL lock.
                    # A cleared vertical signal must never become an unrelated
                    # mint-level emergency when the detailed RPC is unavailable.
                    try:
                        fresh_flash_mints, fresh_risks = await _live_exit_risk_snapshot(supabase_request)
                    except Exception as exc:
                        log.warning(
                            "[Sniper] Risk revalidation unavailable; SELL held mint=%s (%s)",
                            mint, type(exc).__name__,
                        )
                        changed_signal += 1
                        return
                    fresh_risk = _emergency_exit_reason(
                        fresh_row, fresh_flash_mints if reason != "vertical_reversal" else set(), fresh_risks,
                    )
                    if not fresh_risk:
                        changed_signal += 1
                        log.info("[Sniper] Exit signal expired before SELL mint=%s reason=%s", mint, reason)
                        return
                    reason = fresh_risk

                # The current row's last_exit_order_id plus the database retry
                # gate is authoritative here: pending/unknown/confirmed-unfilled
                # orders all return false, while confirmed fills permit the next
                # partial chunk. The initial blocked-mint snapshot remains a
                # fail-safe for orders not yet linked to the position row.
                fresh_previous_exit = str(fresh_row.get("last_exit_order_id") or "")
                if fresh_previous_exit:
                    retry_allowed = await supabase_request(
                        "POST", "rpc/sniper_live_exit_retry_allowed",
                        payload={"p_order_id": fresh_previous_exit, "p_cooldown_seconds": 30},
                    )
                    confirmed_balance = None
                    if retry_allowed is True:
                        # Unknown orders require the expired-blockhash proof path;
                        # terminal FAILED orders require their own chain-status check.
                        # The SQL gate authorizes an attempt but is never chain proof.
                        retry_verified = await _verified_expired_unknown_sell_retry(
                            supabase_request, fresh_previous_exit, mint
                        )
                        if not retry_verified:
                            retry_verified = await _verified_retryable_exit_balance(
                                supabase_request, fresh_previous_exit, mint,
                                retry_gate_authorized=True,
                                position_id=position_id,
                                expected_quantity=fresh_quantity,
                            )
                        if not retry_verified:
                            confirmed_balance = await _verified_confirmed_sell_wallet_balance(
                                supabase_request, fresh_previous_exit, mint, allow_positive_ata_fallback=True
                            )
                            retry_verified = confirmed_balance is not None and confirmed_balance > 0
                    else:
                        # The generic retry gate can be false for a confirmed
                        # fill (for example while its accounting marker is being
                        # refreshed). A confirmed SELL is not an unknown order:
                        # independently prove its signature, fill row and exact
                        # post-SELL wallet balance before allowing continuation.
                        confirmed_balance = await _verified_confirmed_sell_wallet_balance(
                            supabase_request, fresh_previous_exit, mint, allow_positive_ata_fallback=True
                        )
                        retry_verified = confirmed_balance is not None and confirmed_balance > 0
                        if not retry_verified:
                            retry_verified = await _verified_expired_unknown_sell_retry(
                                supabase_request, fresh_previous_exit, mint
                            )
                    if confirmed_balance is not None and confirmed_balance == 0:
                        await _reconcile_confirmed_sell_zero_balance(
                            supabase_request,
                            position_id=position_id,
                            order_id=fresh_previous_exit,
                            mint=mint,
                            expected_quantity=fresh_quantity,
                        )
                        return
                    if not retry_verified:
                        log.info(
                            "[Sniper] SELL retry held by signature/balance verification mint=%s order=%s reason=%s",
                            mint, fresh_previous_exit, reason,
                        )
                        return
                fresh_mark_at = _parse_datetime(fresh_row.get("last_mark_at"))
                fresh_movement_at = (
                    _parse_datetime(fresh_row.get("last_movement_at"))
                    or _parse_datetime(fresh_row.get("opened_at"))
                )
                fresh_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
                mark_age_ms = (
                    round(max(0.0, (fresh_now - fresh_mark_at).total_seconds()) * 1000)
                    if fresh_mark_at else None
                )
                movement_age_s = (
                    round(max(0.0, (fresh_now - fresh_movement_at).total_seconds()), 1)
                    if fresh_movement_at else None
                )
                log.info(
                    "[Sniper] Live SELL serialized preflight mint=%s quantity=%s reason=%s route=%s net_pnl_pct=%s peak_net_pnl_pct=%s mark_price=%s entry_price=%s mark_age_ms=%s movement_age_s=%s idle_exit_seconds=%s",
                    mint, str(fresh_quantity), reason, fresh_row.get("execution_route"),
                    fresh_row.get("net_pnl_pct"), fresh_row.get("peak_net_pnl_pct"),
                    fresh_row.get("last_mark_price"), fresh_row.get("entry_price"),
                    mark_age_ms, movement_age_s, fresh_row.get("idle_exit_seconds"),
                )
                target_quantity = fresh_quantity
                if reason in {"take_profit_stage_1", "take_profit_stage_2"}:
                    stage = 0 if reason == "take_profit_stage_1" else 1
                    target_quantity = _staged_exit_target_quantity(fresh_row, fresh_quantity, stage)
                    if target_quantity <= 0:
                        # Previously confirmed fills may have already met this
                        # cumulative target even if the stage ACK was lost.
                        await supabase_request(
                            "POST", "rpc/sniper_live_position_advance_exit_stage",
                            payload={"p_position_id": position_id, "p_expected_stage": stage},
                        )
                        return
                expected_exit_sol = Decimal(str(fresh_row.get("expected_exit_sol") or "0"))
                if (
                    reason in {"take_profit_stage_1", "take_profit_stage_2"}
                    and target_quantity < fresh_quantity
                    and expected_exit_sol.is_finite()
                    and expected_exit_sol > 0
                ):
                    partial_out_lamports = expected_exit_sol * target_quantity / fresh_quantity * Decimal("1000000000")
                    full_out_lamports = expected_exit_sol * Decimal("1000000000")
                    minimum_out = _sell_min_fee_lamports()
                    if partial_out_lamports < minimum_out <= full_out_lamports:
                        log.warning(
                            "[Sniper] Partial exit below fee floor; promoting to full residual close mint=%s partial_lamports=%s full_lamports=%s minimum_lamports=%s",
                            mint, str(partial_out_lamports), str(full_out_lamports), str(minimum_out),
                        )
                        target_quantity = fresh_quantity
                log.info(
                    "[Sniper] SELL trigger-to-preflight mint=%s reason=%s elapsed_ms=%.1f",
                    mint, reason, (time.monotonic() - detected_at) * 1000,
                )
                result = await _run_priority_live_sell(
                    supabase_request,
                    emergency=(reason in {"flash_dump", "vertical_reversal", "stop", "profit_lock", "trailing_profit_exit"}),
                    telegram_id=telegram_id,
                    position_id=position_id,
                    mint=mint,
                    initial_quantity=fresh_quantity,
                    submit_order=submit_order,
                    simulator=simulate_sell,
                    exit_reason=reason,
                    expected_exit_sol=expected_exit_sol if _live_mark_is_fresh(fresh_row, fresh_now) else Decimal("0"),
                    target_quantity=target_quantity,
                    **({"prefer_jupiter": True} if fresh_row.get("execution_route") in {"jupiter", "boost_listing"} else {}),
                )
                log.info(
                    "[Sniper] SELL trigger-to-result mint=%s reason=%s status=%s elapsed_ms=%.1f",
                    mint, reason, result.get("status") if isinstance(result, dict) else "invalid",
                    (time.monotonic() - detected_at) * 1000,
                )
                # A terminal SELL failure is often returned as a result rather than raised.
                # Run the same non-destructive Mayhem parking proof instead of endlessly
                # retrying a dead curve. Unknown/confirmed-but-unapplied never enter it.
                if (
                    isinstance(result, dict) and result.get("status") == "failed"
                    and result.get("errorCode") in {
                        "confirmed_sell_chain_failure", "wallet_token_balance_check_failed",
                        "shrine_sell_preflight_failed", "jupiter_order_transaction_unavailable",
                        "invalid_preflight_route",
                    }
                ):
                    raise RuntimeError("live_sell_route_check_inconclusive:terminal_sell_failure")
                if isinstance(result, dict) and result.get("status") in {"confirmed", "partial"}:
                    try:
                        await supabase_request(
                            "POST", "rpc/sniper_live_position_clear_exit_unavailable",
                            payload={"p_position_id": position_id},
                        )
                    except Exception as reset_exc:
                        log.warning("[Sniper] Exit-unavailable timer reset failed (%s)", type(reset_exc).__name__)
                if (
                    reason in {"take_profit_stage_1", "take_profit_stage_2"}
                    and isinstance(result, dict)
                    and result.get("status") == "confirmed"
                    and result.get("closed") is False
                ):
                    advanced = await supabase_request(
                        "POST", "rpc/sniper_live_position_advance_exit_stage",
                        payload={
                            "p_position_id": position_id,
                            "p_expected_stage": 0 if reason == "take_profit_stage_1" else 1,
                        },
                    )
                    if advanced is not True:
                        log.warning("[Sniper] Partial profit fill confirmed but exit-stage update failed position=%s", position_id)
            triggered += 1
        except Exception as exc:
            detail = str(exc).strip()
            normalized_detail = detail.lower()
            if "already_pending" in normalized_detail or "cooldown" in normalized_detail:
                log.info(
                    "[Sniper] Existing SELL lock detected; waiting for reconciliation mint=%s",
                    str(row.get("mint") or ""),
                )
                return
            if detail in {"solana_rpc_request_inconclusive", "canonical_sell_balance_unverified"}:
                _record_live_sell_preflight_failure(
                    telegram_id, mint, cooldown_seconds=LIVE_SELL_TRANSIENT_PROBE_RETRY_SECONDS,
                )
            # Non-destructive economic parking requires current market evidence.
            # Missing or stale marks never qualify for the new exception.
            park_mark = None
            mark_current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
            if fresh_row is not None and _live_mark_is_fresh(fresh_row, mark_current):
                try:
                    park_mark = Decimal(str(fresh_row.get("expected_exit_sol") or "0"))
                except (InvalidOperation, TypeError, ValueError):
                    pass
            # Use the existing 90-second LIVE mark freshness policy. The
            # independent Jupiter quote and second simulation are fetched now;
            # the extra 20-second cutoff would starve slow/restarted sweeps.
            economic_park = _economic_mark_below_fee(park_mark)
            mayhem_curve_park = False
            check_park = False
            if detail in {"live_sell_below_fee_floor", "live_sell_no_safe_chunk"}:
                check_park = True
                mayhem_curve_park = await _mayhem_curve_reserve_below_fee(mint)
            elif (
                detail.startswith("live_sell_route_check_inconclusive")
                or detail in {
                    "solana_rpc_request_inconclusive",
                    "canonical_sell_balance_unverified",
                    "no_eligible_providers",
                    "live_sell_route_unavailable",
                }
                or "rpc" in detail.lower()
                or "provider" in detail.lower()
                or "route_unavailable" in detail.lower()
            ):
                mayhem_curve_park = await _mayhem_curve_reserve_below_fee(mint)
                check_park = mayhem_curve_park or economic_park
            if check_park and fresh_row is not None:
                # Start a persistent-unavailability timer. Price/slippage and
                # liquidity failures must persist for five minutes before parking.
                # The database RPC refuses to start/reset this timer on pending,
                # unknown, or confirmed-but-unapplied SELL orders.
                try:
                    verified, verification_reason, verified_quantity = await _verified_live_park_preflight(
                        supabase_request,
                        telegram_id=telegram_id,
                        mint=str(row.get("mint") or ""),
                        quantity=Decimal(str(fresh_row.get("quantity") or row.get("quantity") or "0")),
                        simulator=simulate_sell,
                        expected_exit_sol=park_mark,
                        **({"allow_mayhem_curve_park": True} if mayhem_curve_park else {}),
                        **({"allow_economic_park": True} if economic_park else {}),
                    )
                    log.info(
                        "[Sniper] Verified park preflight mint=%s eligible=%s reason=%s balance=%s",
                        str(row.get("mint") or ""), verified, verification_reason,
                        str(verified_quantity) if verified_quantity is not None else "unavailable",
                    )
                    noted = False
                    if verified and verified_quantity is not None:
                        noted = await supabase_request(
                            "POST", "rpc/sniper_live_position_note_exit_unavailable",
                            payload={
                                "p_position_id": str(row.get("position_id") or ""),
                                "p_reason": (verification_reason if verification_reason in {
                                    _MAYHEM_CURVE_PARK_VERIFICATION, _ECONOMIC_PARK_VERIFICATION,
                                } else detail),
                            },
                        )
                    if noted is True:
                        parked = await supabase_request(
                            "POST", "rpc/sniper_live_position_park_after_verified_exit_failure",
                            payload={
                                "p_position_id": str(row.get("position_id") or ""),
                                "p_verified_quantity": str(verified_quantity),
                                "p_reason": (_MAYHEM_CURVE_PARK_REASON
                                             if verification_reason == _MAYHEM_CURVE_PARK_VERIFICATION
                                             else _ECONOMIC_PARK_REASON
                                             if verification_reason == _ECONOMIC_PARK_VERIFICATION
                                             else "verified_wallet_balance_and_all_sell_routes_unavailable; token balance and cost basis preserved"),
                                "p_min_age_seconds": 300,
                            },
                        )
                        if parked is True:
                            log.warning(
                                "[Sniper] Position parked after verified balance and SELL-route checks mint=%s position=%s",
                                str(row.get("mint") or ""), str(row.get("position_id") or ""),
                            )
                            return
                except Exception as park_exc:
                    log.warning("[Sniper] Timed park guard unavailable (%s)", type(park_exc).__name__)
                finally:
                    # The second verification can itself take longer than the
                    # original cooldown. Refresh it after the entire probe.
                    _record_live_sell_preflight_failure(telegram_id, mint)
            # Provider/RPC/network failures do not start the timer and never
            # release an active slot on their own. Unresolved SELLs remain locked by SQL.
            errors += 1
            safe_code = detail[:120] if detail and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,120}", detail) else "unclassified"
            log.warning(
                "Live exit position check failed (%s) code=%s",
                type(exc).__name__, safe_code,
            )

    selected = ordered_rows[:max(1, min(int(limit), 100))]
    pending = iter(selected)
    seen_keys = set()

    async def _position_worker():
        for row in pending:
            if isinstance(row, dict):
                key = (str(row.get("telegram_id") or ""), str(row.get("mint") or ""))
                if key[0] and key[1]:
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
            await _check_position(row)

    # Preserve ordering and bounded load, but never make a different mint
    # wait for this one's route retries, chunk confirmation or reconciliation.
    workers = [asyncio.create_task(_position_worker())
               for _ in range(min(len(selected), LIVE_EXIT_POSITION_CONCURRENCY))]
    if workers:
        try:
            results = await asyncio.gather(*workers, return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    errors += 1
                    log.warning("[Sniper] independent exit worker failed (%s)", type(result).__name__)
        finally:
            for worker in workers:
                if not worker.done():
                    worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            if momentum_task is not None:
                if not momentum_task.done():
                    momentum_task.cancel()
                await asyncio.gather(momentum_task, return_exceptions=True)
    elif momentum_task is not None:
        momentum_task.cancel()
        await asyncio.gather(momentum_task, return_exceptions=True)
    return {"checked": checked, "triggered": triggered, "stale": stale, "errors": errors,
            "stale_probes": stale_probes, "stale_deferred": stale_deferred,
            "changed_signal": changed_signal,
            "dispatched": dispatched, "execution_deferred": execution_deferred,
            "inflight": len(inflight_sells) if inflight_sells is not None else 0,
            "sweep_ms": round((time.monotonic() - started_at) * 1000)}


async def parked_position_recovery_worker(supabase_request, state) -> None:
    """Disabled by operator request: parked assets must never be auto-sold."""
    state["parkedRecoveryStatus"] = "disabled_by_operator"
    state["parkedRecoveryIntervalSeconds"] = 0
    log.info("[Sniper] Parked-position automatic SELL recovery is disabled")
    return


LIVE_DEX_MAX_IN_FLIGHT = 3  # DB order preparation still enforces all six shared account slots.


async def _run_priority_live_entry_candidates(supabase_request, **kwargs):
    """Run BUY preparation below SELL; optionally reuse a caller-owned lease."""
    priority_already_acquired = bool(kwargs.pop("_priority_already_acquired", False))
    priority_context = getattr(supabase_request, "priority_context", None)
    if not priority_already_acquired and callable(priority_context) and not inspect.iscoroutinefunction(priority_context):
        async with priority_context("buy"):
            return await process_live_entry_candidates(supabase_request, **kwargs)
    return await process_live_entry_candidates(supabase_request, **kwargs)


async def _wait_for_live_entry_wake(wake_event: asyncio.Event, timeout: float) -> bool:
    """Wake an entry sweep after persisted first-launch activity; timeout preserves polling."""
    try:
        await asyncio.wait_for(wake_event.wait(), timeout=max(0.01, float(timeout)))
    except asyncio.TimeoutError:
        return False
    wake_event.clear()
    return True


def _first_launch_queue_latency_ms(queued_at_ms, now_ms=None):
    """Measure enqueue-to-candidate wall-clock latency from the queue timestamp."""
    try:
        queued = int(queued_at_ms or 0)
        current = int(time.time() * 1000) if now_ms is None else int(now_ms)
    except (TypeError, ValueError, OverflowError):
        return None
    if queued <= 0:
        return None
    return max(0, current - queued)


async def _first_launch_event_rpc(supabase_request, event_payload, source, state):
    """Run First Launch persistence at BUY priority and retry one idempotent deadlock."""
    priority_context = getattr(supabase_request, "priority_context", None)
    for attempt in range(2):
        try:
            if callable(priority_context) and not inspect.iscoroutinefunction(priority_context):
                async with priority_context("buy"):
                    return await supabase_request(
                        "POST",
                        "rpc/sniper_first_launch_event_candidates",
                        payload={"p_event": event_payload, "p_source": source},
                    )
            return await supabase_request(
                "POST",
                "rpc/sniper_first_launch_event_candidates",
                payload={"p_event": event_payload, "p_source": source},
            )
        except RuntimeError as exc:
            if str(exc) != "first_launch_rpc_retryable_deadlock" or attempt:
                raise
            state["firstLaunchWorkerDeadlockRetries"] = int(
                state.get("firstLaunchWorkerDeadlockRetries", 0)
            ) + 1
            log.warning(
                "[Sniper][FirstLaunch] retrying idempotent RPC after PostgreSQL deadlock"
            )
            await asyncio.sleep(0.05)


async def first_launch_event_worker(supabase_request, state, event_queue, launch_enabled=None) -> None:
    """Process first BUYs through a dedicated, event-scoped SQL candidate RPC.

    The RPC persists the raw trade and first-launch signal atomically, then
    applies the authoritative ten-second event-freshness/three-second BUY-window gate.
    No broad discovery MUX or enrichment queue is involved.
    """
    while True:
        first = await event_queue.get()
        batch = [first]
        deadline = asyncio.get_running_loop().time() + 0.015
        while len(batch) < 16:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                batch.append(await asyncio.wait_for(event_queue.get(), timeout=remaining))
            except asyncio.TimeoutError:
                break
        started = time.monotonic()
        queued_mints = {
            str(item[0].get("mint") or "").strip()
            for item in batch
            if isinstance(item, (tuple, list)) and item and isinstance(item[0], dict)
            and item[0].get("mint")
        }
        try:
            if launch_enabled is not None and not launch_enabled.is_set():
                state["firstLaunchWorkerSkippedPaused"] = int(state.get("firstLaunchWorkerSkippedPaused", 0)) + len(batch)
                continue
            if not getattr(supabase_request, "db_available", lambda: True)():
                state["firstLaunchWorkerDatabaseSkips"] = int(state.get("firstLaunchWorkerDatabaseSkips", 0)) + len(batch)
                continue
            if not live_execution_ready() or not live_execution_enabled() or not live_buy_enabled():
                state["firstLaunchWorkerGateSkips"] = int(state.get("firstLaunchWorkerGateSkips", 0)) + len(batch)
                continue
            missing = await _live_database_missing_checks(supabase_request, LIVE_ENTRY_DATABASE_CHECKS)
            state["firstLaunchWorkerMissingDatabaseChecks"] = missing
            if missing:
                state["firstLaunchWorkerGateSkips"] = int(state.get("firstLaunchWorkerGateSkips", 0)) + len(batch)
                continue

            events_by_key = {}
            for item in batch:
                if not isinstance(item, (tuple, list)) or len(item) < 2:
                    continue
                event, source = item[0], item[1]
                if not isinstance(event, dict):
                    continue
                try:
                    queued_at_ms = int(item[2] or 0) if len(item) > 2 else 0
                except (TypeError, ValueError, OverflowError):
                    queued_at_ms = 0
                mint = str(event.get("mint") or "").strip()
                signature = str(event.get("signature") or "").strip()
                if not mint or not signature or str(event.get("side") or "").lower() != "buy":
                    continue
                launch_source = (
                    str(item[3] or "").strip()
                    if len(item) > 3
                    else str(event.get("launchSource") or source or "").strip()
                )
                events_by_key.setdefault(
                    (mint, signature),
                    (event, str(source or event.get("source") or ""), queued_at_ms, launch_source),
                )
            if not events_by_key:
                continue

            # First Launch decisions are made only after the complete 3-second
            # first-BUY observation window has closed. Trade ingestion continues
            # independently while this worker waits; the SQL gate then evaluates
            # every persisted BUY signature in the window at once.
            first_buy_at_by_mint = {}
            for (event_mint, _event_signature), (event, _source, _queued_at_ms, _launch_source) in events_by_key.items():
                try:
                    event_at_ms = int(event.get("eventAt"))
                except (TypeError, ValueError, OverflowError):
                    continue
                first_buy_at_by_mint[event_mint] = min(
                    first_buy_at_by_mint.get(event_mint, event_at_ms), event_at_ms
                )
            # Re-evaluate once per mint using its latest observed BUY event.
            # The database query reads the complete persisted three-second window.
            # Do not wait for the latest mint in the whole batch: each mint's
            # three-second window closes independently, otherwise later launches
            # add up to another three seconds of avoidable latency to earlier ones.
            latest_event_by_mint = {}
            for (event_mint, _event_signature), payload in events_by_key.items():
                previous = latest_event_by_mint.get(event_mint)
                if previous is None or int(payload[0].get("eventAt") or 0) >= int(previous[0].get("eventAt") or 0):
                    latest_event_by_mint[event_mint] = payload

            matched = []
            # Close each mint's independent 4-second observation window concurrently.
            # The previous serial loop could wait another full window per preceding mint.
            first_launch_rpc_semaphore = asyncio.Semaphore(4)

            async def _resolve_first_launch_mint(item):
                mint, (event, source, queued_at_ms, launch_source) = item
                first_buy_at = first_buy_at_by_mint.get(mint)
                if first_buy_at is not None:
                    window_deadline_ms = first_buy_at + 4000
                    remaining_ms = window_deadline_ms - int(time.time() * 1000)
                    if remaining_ms > 0:
                        await asyncio.sleep(remaining_ms / 1000.0)
                if launch_enabled is not None and not launch_enabled.is_set():
                    return [], False
                signature = str(event.get("signature") or "")
                event_payload = dict(event)
                event_payload["source"] = source
                async with first_launch_rpc_semaphore:
                    query_started = time.monotonic()
                    rows = await _first_launch_event_rpc(
                        supabase_request, event_payload, source, state
                    )
                    query_ms = int((time.monotonic() - query_started) * 1000)
                if not isinstance(rows, list):
                    state["firstLaunchWorkerQueryErrors"] = int(
                        state.get("firstLaunchWorkerQueryErrors", 0)
                    ) + 1
                    log.warning(
                        "[Sniper][FirstLaunch] direct candidate RPC unavailable mint=%s query_ms=%s",
                        mint, query_ms,
                    )
                    return [], False
                candidates = []
                for row in rows:
                    if not isinstance(row, dict) or str(row.get("mint") or "") != mint:
                        continue
                    candidate = dict(row)
                    candidate["_candidate_feed"] = "sniper_first_launch_event_candidates"
                    candidate["source_keys"] = [
                        f"launch:{launch_source or source}",
                        f"trade:{source}",
                    ]
                    candidate["source_details"] = {
                        "first_launch_event": {
                            "signature": signature,
                            "launch_source": launch_source or source,
                            "trade_source": source,
                            "launch_protocol": str(event.get("launchProtocol") or "")[:32] or None,
                        }
                    }
                    candidates.append((candidate, queued_at_ms))
                log.info(
                    "[Sniper][FirstLaunch] direct_event mint=%s launch_source=%s trade_source=%s candidate=%s query_ms=%s",
                    mint, launch_source or source, source, len(candidates), query_ms,
                )
                return candidates, bool(candidates)

            ordered_mints = sorted(
                latest_event_by_mint.items(),
                key=lambda item: first_buy_at_by_mint.get(
                    item[0], int(item[1][0].get("eventAt") or 0)
                ),
            )
            # Keep the observation gate and maximum four RPCs, but send ready
            # candidates immediately. Rank only the candidates already resolved.
            pending = {asyncio.create_task(_resolve_first_launch_mint(item)): item
                       for item in ordered_mints}
            state["firstLaunchWorkerEvents"] = int(state.get("firstLaunchWorkerEvents", 0)) + len(events_by_key)
            state.setdefault("firstLaunchWorkerCandidates", 0)
            state.setdefault("firstLaunchWorkerNoCandidate", 0)
            try:
                while pending or matched:
                    if launch_enabled is not None and not launch_enabled.is_set():
                        break
                    if pending:
                        done = {task for task in pending if task.done()}
                        if not done and not matched:
                            done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                        for task in done:
                            item = pending.pop(task)
                            try:
                                candidates, event_matched = task.result()
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                state["firstLaunchWorkerQueryErrors"] = int(state.get("firstLaunchWorkerQueryErrors", 0)) + 1
                                log.warning("[Sniper][FirstLaunch] candidate resolve failed mint=%s error=%s",
                                            item[0], type(exc).__name__)
                                continue
                            matched.extend(candidates)
                            state["firstLaunchWorkerCandidates"] = int(state.get("firstLaunchWorkerCandidates", 0)) + len(candidates)
                            if not event_matched:
                                state["firstLaunchWorkerNoCandidate"] = int(state.get("firstLaunchWorkerNoCandidate", 0)) + 1
                    if not matched:
                        continue
                    ranking_now = datetime.now(timezone.utc)
                    matched.sort(key=lambda item: _candidate_priority_sort_key(item[0], ranking_now), reverse=True)
                    row, queued_at_ms = matched.pop(0)
                    if launch_enabled is not None and not launch_enabled.is_set():
                        break
                    mint = str(row.get("mint") or "")
                    queue_latency_ms = _first_launch_queue_latency_ms(queued_at_ms)
                    state["firstLaunchWorkerLastQueueToCandidateMs"] = queue_latency_ms
                    log.info(
                        "[Sniper][FirstLaunch] candidate_ready mint=%s queue_to_candidate_ms=%s worker_batch_ms=%s",
                        mint, queue_latency_ms if queue_latency_ms is not None else -1,
                        int((time.monotonic() - started) * 1000),
                    )
                    # First Launch owns one lease across the candidate operation.
                    # Tell the helper not to acquire the same non-reentrant lease again.
                    priority_context = getattr(supabase_request, "priority_context", None)
                    if callable(priority_context):
                        context = priority_context("buy")
                        if inspect.iscoroutinefunction(priority_context):
                            context = await context
                        async with context:
                            result = await _run_priority_live_entry_candidates(
                                supabase_request, include_dex=False, prefetched_rows=[row],
                                limit=1, launch_enabled=launch_enabled, live_state=state,
                                _priority_already_acquired=True,
                            )
                    else:
                        result = await _run_priority_live_entry_candidates(
                            supabase_request, include_dex=False, prefetched_rows=[row],
                            limit=1, launch_enabled=launch_enabled, live_state=state,
                        )
                    state["firstLaunchWorkerLastResult"] = result
                    state["firstLaunchWorkerBuyOrdersAttempted"] = int(
                        state.get("firstLaunchWorkerBuyOrdersAttempted", 0)
                    ) + sum(int(result.get(key, 0) or 0) for key in ("submitted", "confirmed", "unknown", "failed"))
                    for counter, result_key in (
                        ("firstLaunchWorkerBuyChecked", "checked"),
                        ("firstLaunchWorkerBuySubmitted", "submitted"),
                        ("firstLaunchWorkerBuyConfirmed", "confirmed"),
                        ("firstLaunchWorkerBuyUnknown", "unknown"),
                        ("firstLaunchWorkerBuyFailed", "failed"),
                        ("firstLaunchWorkerBuyErrors", "errors"),
                    ):                        state[counter] = int(state.get(counter, 0)) + int(result.get(result_key, 0) or 0)
                    log.info(
                        "[Sniper][FirstLaunch] candidate_processed mint=%s checked=%s submitted=%s confirmed=%s unknown=%s failed=%s errors=%s sweep_ms=%s",
                        mint, result.get("checked", 0), result.get("submitted", 0),
                        result.get("confirmed", 0), result.get("unknown", 0),
                        result.get("failed", 0), result.get("errors", 0), result.get("sweep_ms", 0),
                    )
            finally:
                for task in pending:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state["firstLaunchWorkerErrors"] = int(state.get("firstLaunchWorkerErrors", 0)) + 1
            log.warning("[Sniper][FirstLaunch] dedicated worker failed (%s)", type(exc).__name__)
        finally:
            state["firstLaunchEntryQueueDepth"] = event_queue.qsize()
            pending_mints = state.get("_firstLaunchQueuedMints")
            if isinstance(pending_mints, set):
                pending_mints.difference_update(queued_mints)
            handled_mints = state.setdefault("_firstLaunchHandledMints", {})
            if isinstance(handled_mints, dict):
                # Suppress the shared Pump sweep only while the 3-second accelerated window settles.
                # If First Launch does not qualify, the ordinary legacy Pump strategy must regain the mint.
                expiry = time.monotonic() + 3.0
                for mint in queued_mints:
                    handled_mints[mint] = expiry
                now_monotonic = time.monotonic()
                for mint, until in list(handled_mints.items()):
                    if until <= now_monotonic:
                        handled_mints.pop(mint, None)
            for _ in batch:
                event_queue.task_done()


async def live_entry_worker(supabase_request, state, launch_enabled=None) -> None:
    wake_event = state.get("_liveEntryWakeEvent")
    if not isinstance(wake_event, asyncio.Event):
        wake_event = asyncio.Event()
        state["_liveEntryWakeEvent"] = wake_event
    last_sweep_log_at = 0.0
    dex_tasks: dict[tuple[str, str], asyncio.Task] = {}
    try:
        while True:
            cycle_started = time.monotonic()
            active_cycle = False
            database_blocked = False
            try:
                if not getattr(supabase_request, "db_available", lambda: True)():
                    state["liveEntryStatus"] = "paused_database_unavailable"
                    await asyncio.sleep(5)
                    continue
                if launch_enabled is not None and not launch_enabled.is_set():
                    state["liveEntryStatus"] = "paused_auto_sniper"
                    await launch_enabled.wait()
                    continue
                if not live_execution_ready() or not live_execution_enabled():
                    state["liveEntryStatus"] = "locked"
                else:
                    missing = await _live_database_missing_checks(supabase_request, LIVE_ENTRY_DATABASE_CHECKS)
                    state["liveEntryMissingDatabaseChecks"] = missing
                    if missing:
                        database_blocked = True
                        state["liveEntryStatus"] = "locked_database_migrations"
                    elif not live_buy_enabled():
                        state["liveEntryStatus"] = "paused_buys_disabled"
                    elif launch_enabled is not None and not launch_enabled.is_set():
                        state["liveEntryStatus"] = "paused_auto_sniper"
                    else:
                        _schedule_live_profitability_refresh(supabase_request)
                        rows = await _load_live_entry_candidate_rows(supabase_request, include_dex=True)
                        for key, dex_task in list(dex_tasks.items()):
                            if not dex_task.done():
                                continue
                            try:
                                dex_result = dex_task.result()
                                state["dexLiveEntryLastSweep"] = dex_result
                                log.info(
                                    "[Sniper] DEX/Boost entry task mint=%s checked=%s submitted=%s confirmed=%s unknown=%s failed=%s errors=%s stale=%s lp_checked=%s lp_second_checked=%s lp_unlocked_first=%s lp_unlocked_second=%s lp_first_ms_avg=%s lp_first_ms_max=%s lp_second_ms_avg=%s lp_second_ms_max=%s candidate_age_max_ms=%s sweep_ms=%s",
                                    key[1], dex_result.get("checked", 0), dex_result.get("submitted", 0),
                                    dex_result.get("confirmed", 0), dex_result.get("unknown", 0),
                                    dex_result.get("failed", 0), dex_result.get("errors", 0),
                                    dex_result.get("stale", 0), dex_result.get("lp_checked", 0),
                                    dex_result.get("lp_second_checked", 0),
                                    dex_result.get("lp_unlocked_first", 0),
                                    dex_result.get("lp_unlocked_second", 0),
                                    dex_result.get("lp_first_ms_avg", 0), dex_result.get("lp_first_ms_max", 0),
                                    dex_result.get("lp_second_ms_avg", 0), dex_result.get("lp_second_ms_max", 0),
                                    dex_result.get("candidate_age_max_ms", 0), dex_result.get("sweep_ms", 0),
                                )
                            except Exception as exc:
                                log.warning("[Sniper] DEX entry lane failed mint=%s (%s)", key[1], type(exc).__name__)
                            dex_tasks.pop(key, None)
                        if isinstance(rows, list):
                            # The dedicated First Launch worker owns queued mints;
                            # keep the shared sweep from racing its event-triggered path.
                            first_launch_pending = state.get("_firstLaunchQueuedMints")
                            first_launch_handled = state.get("_firstLaunchHandledMints")
                            if ((isinstance(first_launch_pending, set) and first_launch_pending)
                                    or isinstance(first_launch_handled, dict)):
                                now_monotonic = time.monotonic()
                                if isinstance(first_launch_handled, dict):
                                    for mint, until in list(first_launch_handled.items()):
                                        if until <= now_monotonic:
                                            first_launch_handled.pop(mint, None)
                                rows = [r for r in rows if not isinstance(r, dict)
                                        or (
                                            str(r.get("mint") or "") not in (first_launch_pending or set())
                                            and str(r.get("mint") or "") not in (first_launch_handled or {})
                                        )]
                            # Remove already rejected/terminal cycles before
                            # taking task slots or truncating the Pump scan.
                            raw_count = len(rows)
                            rows = [r for r in rows if isinstance(r, dict) and _entry_scheduler_eligible(r)]
                            state["liveEntrySchedulerFiltered"] = raw_count - len(rows)
                            # Rank the complete candidate set before splitting lanes. The SQL
                            # MUX returns an interleaved sample so its old route precedence
                            # cannot truncate every Jupiter/Pump candidate before this point.
                            ranking_now = datetime.now(timezone.utc)
                            rows = sorted(
                                (r for r in rows if isinstance(r, dict)),
                                key=lambda row: _candidate_priority_sort_key(row, ranking_now),
                                reverse=True,
                            )
                            # Observational Bitquery metrics only; never used by the entry scheduler.
                            state["bitqueryCandidateMints"] = list(dict.fromkeys(
                                str(row.get("mint"))
                                for row in rows
                                if isinstance(row, dict) and row.get("mint")
                            ))[:5]
                            dex_rows = [r for r in rows if r.get("execution_route") == "jupiter"]
                            # Only the exact GeckoTerminal launch + GMGN CTO trade pair
                            # gets its additional DEX-lane priority and doubled lot.
                            dex_rows = _prioritize_gecko_gmgn_cto(dex_rows)
                            boost_rows = [r for r in rows if r.get("execution_route") == "boost_listing"]
                            # Ordinary legacy Pump discovery is temporarily disabled in the shared
                            # LIVE entry sweep so experimental Pre-Launch keeps the execution
                            # capacity. Dedicated Pre-Launch and First Launch workers submit
                            # prefetched candidates directly and remain enabled; Boost stays here.
                            pump_rows = [r for r in rows if r.get("execution_route") == "boost_listing"]
                            state["ordinaryPumpCandidatesSuppressed"] = int(
                                state.get("ordinaryPumpCandidatesSuppressed", 0)
                            ) + sum(1 for r in rows if r.get("execution_route", "pump") == "pump")
                            # Scan Jupiter and Boost/Listing independently without
                            # waiting on their quotes or confirmations in the Pump lane.
                            # The DB serializes preparation per account and will
                            # reject excess slots; never start duplicate mint tasks.
                            eligible_dex = []
                            for candidate in sorted(
                                dex_rows + boost_rows,
                                key=lambda row: _candidate_priority_sort_key(row, ranking_now),
                                reverse=True,
                            ):
                                entry_at = _parse_datetime(candidate.get("entry_at"))
                                now = datetime.now(timezone.utc)
                                max_age = 170 if candidate.get("execution_route") == "boost_listing" else LIVE_ENTRY_MAX_LATEST_TRADE_AGE_SECONDS
                                if entry_at is not None and now - timedelta(seconds=max_age) <= entry_at <= now + timedelta(seconds=5):
                                    # Do not discard PENDING candidates here; the async
                                    # entry processor performs the bounded wait + second check.
                                    eligible_dex.append(candidate)
                            for candidate in eligible_dex:
                                if len(dex_tasks) >= LIVE_DEX_MAX_IN_FLIGHT:
                                    break
                                key = (str(candidate.get("telegram_id") or ""), str(candidate.get("mint") or ""))
                                if key in dex_tasks:
                                    continue
                                dex_tasks[key] = asyncio.create_task(_run_priority_live_entry_candidates(
                                    supabase_request, include_dex=True, prefetched_rows=[candidate], limit=1, launch_enabled=launch_enabled, live_state=state),
                                    name="sniper-live-dex-entry")
                            result = await _run_priority_live_entry_candidates(
                                supabase_request, prefetched_rows=pump_rows,
                                include_dex=any(
                                    isinstance(candidate, dict)
                                    and candidate.get("execution_route") == "boost_listing"
                                    for candidate in pump_rows
                                ),
                                launch_enabled=launch_enabled,
                                live_state=state,
                            )
                        else:
                            result = {"checked": 0, "submitted": 0, "confirmed": 0, "unknown": 0,
                                      "failed": 0, "errors": 1}
                        state["dexLiveEntryInFlightCount"] = sum(not task.done() for task in dex_tasks.values())
                        state["dexLiveEntryInFlight"] = bool(state["dexLiveEntryInFlightCount"])
                        active_cycle = not result.get("errors")
                        state["liveEntryStatus"] = "active"
                        state["liveEntryLastAt"] = int(time.time() * 1000)
                        state["liveEntryLastSweep"] = result
                        state["lpGuard"] = LP_GUARD.snapshot()
                        now_monotonic = time.monotonic()
                        if result["checked"] or now_monotonic - last_sweep_log_at >= 30.0:
                            log.info("[Sniper] Live entry sweep checked=%s submitted=%s confirmed=%s unknown=%s failed=%s errors=%s stale=%s lp_checked=%s lp_second_checked=%s lp_unlocked=%s lp_unlocked_first=%s lp_unlocked_second=%s lp_first_ms_avg=%s lp_first_ms_max=%s lp_second_ms_avg=%s lp_second_ms_max=%s candidate_age_max_ms=%s sweep_ms=%s", result["checked"], result.get("submitted", 0), result["confirmed"], result.get("unknown", 0), result["failed"], result["errors"], result.get("stale", 0), result.get("lp_checked", 0), result.get("lp_second_checked", 0), result.get("lp_unlocked", 0), result.get("lp_unlocked_first", 0), result.get("lp_unlocked_second", 0), result.get("lp_first_ms_avg", 0), result.get("lp_first_ms_max", 0), result.get("lp_second_ms_avg", 0), result.get("lp_second_ms_max", 0), result.get("candidate_age_max_ms", 0), result.get("sweep_ms", 0))
                            last_sweep_log_at = now_monotonic
            except asyncio.CancelledError:
                raise
            except LiveDatabaseHealthUnavailable:
                state["liveEntryStatus"] = "paused_database_unavailable"
                state["liveEntryMissingDatabaseChecks"] = []
                state["liveEntryLastError"] = "LiveDatabaseHealthUnavailable"
                log.warning("[Sniper] Live entry database health probe unavailable; retrying shortly")
            except Exception as exc:
                state["liveEntryStatus"] = "error"
                state["liveEntryLastError"] = type(exc).__name__
                log.warning("[Sniper] Live entry worker failed (%s)", type(exc).__name__)
            if database_blocked or state.get("liveEntryStatus") == "error":
                await asyncio.sleep(30.0)
                continue
            try:
                interval = float(os.getenv("SNIPER_LIVE_ENTRY_INTERVAL_SECONDS", "5.0"))
            except (TypeError, ValueError):
                interval = 5.0
            cadence = min(15.0, max(5.0, interval))
            # No extra post-order pause: the normal idle cadence is unchanged, and
            # a sweep that spent it confirming a trade can immediately check again.
            elapsed = time.monotonic() - cycle_started if active_cycle else 0.0
            await _wait_for_live_entry_wake(wake_event, max(0.01, cadence - elapsed))
    finally:
        for task in dex_tasks.values():
            task.cancel()
        if dex_tasks:
            await asyncio.gather(*dex_tasks.values(), return_exceptions=True)


async def _run_priority_live_exit_sweep(supabase_request, *, stale_probe_schedule, position_snapshot_rpc, unknown_sell_orders=None, inflight_sells=None):
    """Run exit readiness and position processing ahead of ordinary DB work."""
    priority_context = getattr(supabase_request, "priority_context", None)
    if callable(priority_context) and not inspect.iscoroutinefunction(priority_context):
        async with priority_context("sell"):
            missing = await _live_database_missing_checks(supabase_request, LIVE_EXIT_DATABASE_CHECKS)
            if missing:
                return missing, None
            result = await process_live_exit_positions(
                supabase_request,
                unknown_sell_orders=unknown_sell_orders,
                stale_probe_schedule=stale_probe_schedule,
                position_snapshot_rpc=position_snapshot_rpc,
                **({"inflight_sells": inflight_sells} if inflight_sells is not None else {}),
            )
            return [], result
    missing = await _live_database_missing_checks(supabase_request, LIVE_EXIT_DATABASE_CHECKS)
    if missing:
        return missing, None
    result = await process_live_exit_positions(
        supabase_request,
        unknown_sell_orders=unknown_sell_orders,
        stale_probe_schedule=stale_probe_schedule,
        position_snapshot_rpc=position_snapshot_rpc,
        **({"inflight_sells": inflight_sells} if inflight_sells is not None else {}),
    )
    return [], result


async def _wait_for_live_exit_wake(wake_event: asyncio.Event, timeout: float) -> bool:
    """Wake an exit sweep early after a fresh Live mark; timeout preserves polling."""
    try:
        await asyncio.wait_for(wake_event.wait(), timeout=max(0.01, float(timeout)))
    except asyncio.TimeoutError:
        return False
    wake_event.clear()
    return True


async def zombcash_repeat_buy_worker(supabase_request, state) -> None:
    """Repeat the fixed-mint direct BUY only after a fully closed direct position."""
    mint = "6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump"
    while True:
        try:
            if (not getattr(supabase_request, "db_available", lambda: True)()
                    or not live_execution_ready() or not live_execution_enabled()
                    or not live_buy_enabled()):
                state["zombcashRepeatBuyStatus"] = "paused_live_gate"
            else:
                candidates = await supabase_request(
                    "POST", "rpc/sniper_zombcash_repeat_buy_candidates", payload={}
                )
                if not isinstance(candidates, list):
                    raise RuntimeError("repeat_buy_candidates_unavailable")
                submitted = 0
                for candidate in candidates[:10]:
                    if not isinstance(candidate, dict):
                        continue
                    try:
                        telegram_id = int(candidate.get("telegram_id") or 0)
                        position_id = str(candidate.get("position_id") or "")
                        candidate_mint = str(candidate.get("mint") or "")
                        if telegram_id <= 0 or not position_id or candidate_mint != mint:
                            continue
                        settings = await supabase_request(
                            "POST", "rpc/sniper_user_settings_get",
                            payload={"p_telegram_id": telegram_id},
                        )
                        if (not isinstance(settings, dict)
                                or settings.get("buy_zombcash") is not True
                                or settings.get("mode") != "live"
                                or settings.get("enabled") is not True
                                or settings.get("live_armed") is not True):
                            continue
                        amount = float(settings.get("max_trade_sol") or 0)
                        if not math.isfinite(amount) or amount <= 0:
                            continue
                        client_order_id = str(uuid.uuid4())
                        claimed = await supabase_request(
                            "POST", "rpc/sniper_zombcash_repeat_buy_claim",
                            payload={
                                "p_telegram_id": telegram_id,
                                "p_position_id": position_id,
                                "p_mint": mint,
                                "p_client_order_id": client_order_id,
                            },
                        )
                        if claimed is not True:
                            continue
                        try:
                            result = await submit_live_order(
                                telegram_id=telegram_id,
                                client_order_id=client_order_id,
                                mint=mint,
                                side="buy",
                                amount=amount,
                                supabase_request=supabase_request,
                                pool="zombcash_direct",
                                source_attribution={
                                    "source_keys": ["zombcash_direct"],
                                    "source_details": {"zombcash_direct": {"mint": mint}},
                                    "execution_route": "pump",
                                    "source_status": "repeat_after_confirmed_close",
                                    "candidate_feed": "zombcash_repeat_buy_worker",
                                    "previous_position_id": position_id,
                                },
                            )
                            status = str(result.get("status") or "unknown") if isinstance(result, dict) else "unknown"
                            await supabase_request(
                                "POST", "rpc/sniper_zombcash_repeat_buy_finish",
                                payload={
                                    "p_position_id": position_id,
                                    "p_state": "submitted" if status in {"confirmed","submitted","unknown","broadcasting"} else "failed",
                                    "p_error_code": None if status in {"confirmed","submitted","unknown","broadcasting"} else str((result or {}).get("errorCode") or "repeat_buy_failed"),
                                },
                            )
                            submitted += 1
                            log.info("[Sniper][ZOMBCASH] repeat BUY submitted telegram_id=%s previous_position=%s status=%s", telegram_id, position_id, status)
                        except Exception as exc:
                            await supabase_request(
                                "POST", "rpc/sniper_zombcash_repeat_buy_finish",
                                payload={"p_position_id": position_id, "p_state": "failed", "p_error_code": (f"{type(exc).__name__}:{str(exc)}"[:120])},
                            )
                            log.warning("[Sniper][ZOMBCASH] repeat BUY failed telegram_id=%s error_type=%s error=%s", telegram_id, type(exc).__name__, str(exc)[:180])
                    except Exception as exc:
                        log.warning("[Sniper][ZOMBCASH] repeat cycle candidate failed error_type=%s error=%s", type(exc).__name__, str(exc)[:180])
                state["zombcashRepeatBuyStatus"] = "active"
                state["zombcashRepeatBuyLastSubmitted"] = submitted
                state["zombcashRepeatBuyLastAt"] = int(time.time() * 1000)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state["zombcashRepeatBuyStatus"] = "error"
            state["zombcashRepeatBuyLastError"] = type(exc).__name__
            log.warning("[Sniper][ZOMBCASH] repeat BUY worker failed error_type=%s error=%s", type(exc).__name__, str(exc)[:180])
        await asyncio.sleep(5)


async def live_exit_worker(supabase_request, state) -> None:
    stale_probe_schedule: dict[str, float] = {}
    inflight_sells: dict[tuple[int, str], asyncio.Task] = {}
    wake_event = state.get("_liveExitWakeEvent")
    if not isinstance(wake_event, asyncio.Event):
        wake_event = asyncio.Event()
        state["_liveExitWakeEvent"] = wake_event
    # The status-aware active-only RPC is installed in production. Default to
    # open positions only so parked ledger assets never enter automatic SELL
    # polling; manual SELL of parked assets uses its separate path.
    active_only = os.getenv("SNIPER_LIVE_ACTIVE_EXIT_SNAPSHOT_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
    position_snapshot_rpc = ("rpc/sniper_live_auto_exit_positions" if active_only
                             else "rpc/sniper_live_all_exit_positions_dex_aware")
    state["liveExitActiveOnly"] = active_only
    log.info("[Sniper] Live exit position snapshot active_only=%s", active_only)
    last_log_at = 0.0
    last_gate = None
    try:
        while True:
            cycle_started = time.monotonic()
            database_blocked = False
            health_unavailable = False
            try:
                if not getattr(supabase_request, "db_available", lambda: True)():
                    state["liveExitStatus"] = "paused_database_unavailable"
                    await _wait_for_live_exit_wake(wake_event, 5.0)
                    continue
                if not live_execution_ready():
                    gate = "locked_execution_config"
                    state["liveExitStatus"] = gate
                elif not live_execution_enabled():
                    gate = "locked_global_switch"
                    state["liveExitStatus"] = gate
                else:
                    missing, result = await _run_priority_live_exit_sweep(
                        supabase_request,
                        stale_probe_schedule=stale_probe_schedule,
                        position_snapshot_rpc=position_snapshot_rpc,
                        unknown_sell_orders=state.get("liveUnknownSellOrders"),
                        inflight_sells=inflight_sells,
                    )
                    state["liveExitMissingDatabaseChecks"] = missing
                    if missing:
                        database_blocked = True
                        gate = "locked_database_migrations"
                        state["liveExitStatus"] = gate
                    else:
                        gate = "active"
                        state["liveExitStatus"] = gate
                        state["liveExitLastAt"] = int(time.time() * 1000)
                        state["liveExitLastSweep"] = result
                        now_monotonic = time.monotonic()
                        if result.get("dispatched") or result["triggered"] or now_monotonic - last_log_at >= 30.0:
                            log.info(
                                "[Sniper] Live exit sweep gate=active checked=%s triggered=%s stale=%s errors=%s unknown_sell_candidates=%s stale_probes=%s stale_deferred=%s changed_signal=%s sweep_ms=%s dispatched=%s execution_deferred=%s inflight=%s",
                                result["checked"], result["triggered"], result["stale"], result["errors"],
                                len(state.get("liveUnknownSellOrders") or []),
                                result.get("stale_probes", 0), result.get("stale_deferred", 0),
                                result.get("changed_signal", 0), result.get("sweep_ms", 0),
                                result.get("dispatched", 0), result.get("execution_deferred", 0),
                                len(inflight_sells),
                            )
                            last_log_at = now_monotonic
                now_monotonic = time.monotonic()
                if gate != last_gate or now_monotonic - last_log_at >= 30.0:
                    log.info("[Sniper] Live exit worker gate=%s", gate)
                    last_gate = gate
                    last_log_at = now_monotonic
            except asyncio.CancelledError:
                raise
            except LiveDatabaseHealthUnavailable:
                database_blocked = True
                health_unavailable = True
                state["liveExitStatus"] = "paused_database_unavailable"
                state["liveExitMissingDatabaseChecks"] = []
                state["liveExitLastError"] = "LiveDatabaseHealthUnavailable"
                log.warning("[Sniper] Live exit database health probe unavailable; retrying shortly")
            except Exception as exc:
                database_blocked = True
                state["liveExitStatus"] = "error"
                state["liveExitLastError"] = type(exc).__name__
                log.warning("[Sniper] Live exit worker failed (%s)", type(exc).__name__)
            if database_blocked:
                await _wait_for_live_exit_wake(wake_event, 5.0 if health_unavailable else 30.0)
                continue
            if gate == "active" and len(inflight_sells) >= LIVE_EXIT_POSITION_CONCURRENCY:
                # No spare execution lane; as soon as one finishes, scan fresh
                # marks immediately instead of waiting for the whole batch.
                await asyncio.wait(list(inflight_sells.values()), return_when=asyncio.FIRST_COMPLETED)
                continue
            try:
                interval = float(os.getenv("SNIPER_LIVE_EXIT_INTERVAL_SECONDS", "5.0"))
            except (TypeError, ValueError):
                interval = 5.0
            cadence = min(10.0, max(5.0, interval))
            # A SELL sweep may have spent the entire cadence confirming orders.
            # Do not add another five seconds on top of that elapsed time.
            await _wait_for_live_exit_wake(wake_event, max(0.01, cadence - (time.monotonic() - cycle_started)))
    finally:
        pending = list(inflight_sells.values())
        if pending:
            # Do not cancel a possibly broadcast transaction on scanner shutdown.
            await asyncio.gather(*pending, return_exceptions=True)
