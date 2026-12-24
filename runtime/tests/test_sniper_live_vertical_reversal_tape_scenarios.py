import unittest


def vertical_tape_risk(
    prices,
    *,
    event_times=None,
    received_age_seconds=0.0,
):
    """Reference model of the two-argument Production RPC tape predicate.

    Prices and event_times are chronological (oldest first). This mirrors the
    SQL guard's 4x run-up, latest-six down-tick count, timestamp-normalized
    slope fade, 3-second fade window, and 10-second receipt freshness check.
    It is deliberately a pure offline model; it does not call Production.
    """
    if not prices or received_age_seconds > 10:
        return False
    if event_times is None:
        event_times = list(range(len(prices)))
    if len(event_times) != len(prices):
        raise ValueError("event_times and prices must have equal lengths")
    if len(prices) < 2 or prices[0] <= 0:
        return False

    first_price = prices[0]
    peak_price = max(prices)
    if peak_price < first_price * 4.0:
        return False

    transitions = []
    for index in range(1, len(prices)):
        elapsed = max(float(event_times[index]) - float(event_times[index - 1]), 0.05)
        change_per_second = (prices[index] / prices[index - 1] - 1.0) / elapsed
        transitions.append(change_per_second)

    # SQL rn <= 6 counts the six newest rows, each compared with its older row.
    down_ticks = sum(delta < 0 for delta in transitions[-6:])

    # SQL rn 5..12 and rn 1..4, translated to chronological transitions.
    prior = transitions[-12:-4]
    recent = transitions[-4:]
    prior_slope = sum(prior) / len(prior) if prior else None
    recent_slope = sum(recent) / len(recent) if recent else None
    recent_non_rising = sum(delta <= 0 for delta in recent)
    recent_span = (
        float(event_times[-1]) - float(event_times[-4])
        if len(event_times) >= 4
        else 0.0
    )

    grind_fade = (
        prior_slope is not None
        and recent_slope is not None
        and prior_slope > 0
        and recent_slope <= prior_slope * 0.25
        and recent_non_rising >= 2
        and recent_span >= 3.0
    )
    return down_ticks >= 3 or grind_fade


class VerticalGuardHistoricalTapeScenarios(unittest.TestCase):
    def test_interleaved_down_ticks_after_four_x_impulse_trigger(self):
        prices = [
            1.0, 1.3, 1.8, 2.5, 3.2, 4.1, 4.0,
            4.05, 3.98, 4.02, 3.95, 3.9, 3.92,
        ]
        self.assertTrue(vertical_tape_risk(prices))

    def test_slow_grind_fade_after_four_x_impulse_triggers_by_slope(self):
        prices = [
            1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0,
            4.05, 4.10, 4.15, 4.20, 4.20, 4.20, 4.2001,
        ]
        self.assertTrue(vertical_tape_risk(prices))

    def test_ordinary_pause_without_four_x_impulse_does_not_trigger(self):
        prices = [
            1.0, 1.3, 1.8, 2.2, 2.5, 2.8, 2.9,
            2.91, 2.91, 2.92, 2.91, 2.91, 2.91,
        ]
        self.assertFalse(vertical_tape_risk(prices))

    def test_continuing_impulse_without_reversal_does_not_trigger(self):
        prices = [
            1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0,
            4.2, 4.4, 4.6, 4.8, 5.0, 5.2,
        ]
        self.assertFalse(vertical_tape_risk(prices))

    def test_stale_tape_does_not_trigger(self):
        prices = [
            1.0, 1.3, 1.8, 2.5, 3.2, 4.1, 4.0,
            4.05, 3.98, 4.02, 3.95, 3.9, 3.92,
        ]
        self.assertFalse(vertical_tape_risk(prices, received_age_seconds=11))

    def test_two_down_ticks_with_recovery_are_not_enough(self):
        prices = [
            1.0, 1.5, 2.0, 3.0, 4.0, 4.1, 4.2,
            4.1, 4.0, 4.1, 4.2, 4.3, 4.4,
        ]
        self.assertFalse(vertical_tape_risk(prices))

    def test_grind_fade_requires_three_second_recent_window(self):
        prices = [
            1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0,
            4.05, 4.10, 4.15, 4.20, 4.20, 4.20, 4.2001,
        ]
        event_times = [i * 0.5 for i in range(len(prices))]
        self.assertFalse(vertical_tape_risk(prices, event_times=event_times))

    def test_incomplete_tape_without_reversal_context_does_not_trigger(self):
        self.assertFalse(vertical_tape_risk([1.0, 2.0, 3.0, 4.0]))


if __name__ == "__main__":
    unittest.main()
