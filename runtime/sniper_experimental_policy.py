"""Opt-in review-only policies; defaults preserve existing live behavior."""
from __future__ import annotations

import math
import os


def _enabled(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def experimental_runner_enabled() -> bool:
    return _enabled("SNIPER_EXPERIMENTAL_EXIT_RUNNER")


def experimental_entry_enabled() -> bool:
    """Remove the unsupported exact-pair priority/double-lot by default.

    Set SNIPER_EXPERIMENTAL_NO_DOUBLE_LOT=0 only to restore the legacy behavior.
    """
    return os.getenv("SNIPER_EXPERIMENTAL_NO_DOUBLE_LOT", "1").strip().lower() in {
        "1", "true", "yes", "on",
    }


def runner_price_exit_reason(*, net_pct: float, peak: float, take_profit: float,
                             hard_stop: float, trailing: float, route: str,
                             stage: int) -> str | None:
    """Candidate rules for prospective testing, not a backtested profit claim.

    Inputs are current whole-position marked net P/L percentages, not prices.
    Existing durable stages dispose of 30% / 60% cumulatively; the remaining
    40% follows a gain-sensitive trailing floor. No prices or fills are invented.
    """
    if not all(math.isfinite(v) for v in (net_pct, peak, take_profit, hard_stop, trailing)):
        return None
    if stage not in (0, 1, 2):
        return None
    peak = max(peak, net_pct)
    # Production outcome review found 487 positions that peaked >=12% and
    # closed non-positive. Use 12% as the Pump/First Launch stage-1 trigger;
    # Boost/Jupiter retain their configured per-position target.
    first_target = take_profit if route in {"boost_listing", "jupiter"} and take_profit > 0 else 12.0
    second_target = max(25.0, first_target + 10.0)
    # Never relax a configured stop. Test a 20-point cap only before ANY
    # profitable stage; this is a trigger, NOT a guaranteed fill price.
    if hard_stop > 0 and net_pct <= -hard_stop:
        return "stop"
    if stage == 0 and peak < first_target and net_pct <= -20.0:
        return "stop"
    if stage == 0 and net_pct >= first_target:
        return "take_profit_stage_1"
    if stage == 1 and net_pct >= second_target:
        return "take_profit_stage_2"
    base_distance = max(8.0, min(10.0, trailing or 9.0))
    if stage < 2 and peak >= first_target:
        if net_pct <= max(0.0, peak - base_distance):
            return "profit_lock"
    if stage == 2 and peak >= second_target:
        # Strong runners get more breathing room: 20% of peak gain, capped at
        # 40 percentage points. Retain at least the first-target mark.
        distance = max(base_distance, min(40.0, 0.20 * peak))
        if net_pct <= max(first_target, peak - distance):
            return "trailing_profit_exit"
    return None
