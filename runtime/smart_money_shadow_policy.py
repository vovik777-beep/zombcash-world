"""Pure exit-policy calculations for Smart Money paper positions."""

def calculate_shadow_pnl(entry_price, current_price, fee_rate=0.01):
    entry = float(entry_price or 0)
    price = float(current_price or 0)
    fee = float(fee_rate)
    if entry <= 0 or price <= 0 or fee < 0 or fee >= 1:
        raise ValueError("invalid_price_or_fee")
    raw_pct = (price / entry - 1.0) * 100.0
    net_pct = ((price / entry) * (1.0 - fee) ** 2 - 1.0) * 100.0
    return raw_pct, net_pct


def evaluate_shadow_exit(
    entry_price,
    current_price,
    peak_price,
    trailing_armed=False,
    *,
    stop_loss_pct=30.0,
    trailing_trigger_pct=30.0,
    trailing_distance_pct=15.0,
    fee_rate=0.01,
):
    raw_pct, net_pct = calculate_shadow_pnl(entry_price, current_price, fee_rate)
    peak = max(float(peak_price or entry_price), float(current_price))
    armed = bool(trailing_armed) or net_pct >= float(trailing_trigger_pct)
    stop = peak * (1.0 - float(trailing_distance_pct) / 100.0) if armed else None
    reason = None
    if net_pct <= -float(stop_loss_pct):
        reason = "stop_loss"
    elif armed and float(current_price) <= stop:
        reason = "trailing_stop"
    return {
        "pnl_pct": raw_pct,
        "net_pnl_pct": net_pct,
        "peak_price": peak,
        "trailing_armed": armed,
        "trailing_stop_price": stop,
        "exit_reason": reason,
    }
