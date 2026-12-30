"""Review-driven entry adjustment and opt-in experimental exit policy."""
from __future__ import annotations

import math
import os


def _enabled(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def experimental_runner_enabled() -> bool:
    return _enabled("SNIPER_EXPERIMENTAL_EXIT_RUNNER")


def experimental_entry_enabled() -> bool:
    """Disable the unsupported source-pair override unless explicitly re-armed."""
    return not _enabled("SNIPER_ENABLE_LEGACY_GECKO_GMGN_DOUBLE_LOT")


def relative_runner_retraced(*, mark_price, peak_mark_price, entry_price, base_distance: float) -> bool | None:
    """Compare actual SOL/token marks, independent of partial exits and fees.

    None means the durable price watermark is unavailable; the caller keeps
    the previously deployed P&L protection rather than guessing a price.
    Distance is relative to the peak market price, not entry-P&L points.
    """
    try:
        mark = float(mark_price)
        high = float(peak_mark_price)
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(x) and x > 0 for x in (mark, high)):
        return None
    if mark >= high:
        return False
    try:
        entry = float(entry_price)
    except (TypeError, ValueError, OverflowError):
        entry = 0.0
    if math.isfinite(entry) and entry > 0:
        gain = max(0.0, (high / entry - 1.0) * 100.0)
    else:
        gain = 0.0
    # Smooth adaptive relative distance: 8% at +30%, 12% at +100%,
    # 18% at +300%, 20% at +500% and above. No extra time gate.
    if gain <= 100.0:
        adaptive = 8.0 + 4.0 * max(0.0, min(1.0, (gain - 30.0) / 70.0))
    elif gain <= 300.0:
        adaptive = 12.0 + 6.0 * (gain - 100.0) / 200.0
    else:
        adaptive = 18.0 + 2.0 * min(1.0, (gain - 300.0) / 200.0)
    distance = max(base_distance, adaptive)
    threshold = high * (1.0 - distance / 100.0)
    return mark <= threshold or math.isclose(mark, threshold, rel_tol=1e-12, abs_tol=0.0)


def runner_price_exit_reason(*, net_pct: float, peak: float, take_profit: float,
                             hard_stop: float, trailing: float, route: str,
                             stage: int, mark_price=None, peak_mark_price=None,
                             entry_price=None) -> str | None:
    """Candidate rules for prospective testing, not a backtested profit claim.

    Net P/L controls the configured stop, partial targets and the financial
    profit floor. The remaining 40% follows the durable SOL/token peak
    independently of realized proceeds. Never infer a token price from P/L.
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
    # Respect the configured stop, including the caller's execution buffer.
    # Do not add a second, hard-coded -20% stop.
    if hard_stop > 0 and net_pct <= -hard_stop:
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
        # Preserve the existing net profit floor. Use the real price watermark
        # for the runner; old snapshots without one retain the old guard.
        retraced = relative_runner_retraced(
            mark_price=mark_price, peak_mark_price=peak_mark_price,
            entry_price=entry_price, base_distance=base_distance,
        )
        if retraced is None:
            distance = max(base_distance, min(40.0, 0.20 * peak))
            retraced = net_pct <= peak - distance
        if net_pct <= first_target or retraced:
            return "trailing_profit_exit"
    return None
