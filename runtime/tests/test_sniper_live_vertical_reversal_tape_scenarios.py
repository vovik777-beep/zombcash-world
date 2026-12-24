import unittest


def vertical_tape_risk(prices, *, received_age_seconds=0.0, minimum_ticks=13):
    """Deterministic fixture model of the SQL tape guard, prices newest-last."""
    if received_age_seconds > 10 or len(prices) < minimum_ticks:
        return False
    first_price = prices[0]
    peak_price = max(prices)
    if first_price <= 0 or peak_price < first_price * 4.0:
        return False
    transitions = [
        (prices[i] / prices[i - 1]) - 1.0
        for i in range(1, len(prices))
    ]
    down_ticks = sum(delta < 0 for delta in transitions[-6:])
    # SQL orders newest first: rn 5..12 are older context; rn 1..4 recent.
    # Here transitions are chronological, so slice the equivalent ranges.
    prior = transitions[-12:-4]
    recent = transitions[-4:]
    prior_slope = sum(prior) / len(prior) if prior else 0.0
    recent_slope = sum(recent) / len(recent) if recent else 0.0
    recent_non_rising = sum(delta <= 0 for delta in recent)
    return down_ticks >= 3 or (
        prior_slope > 0
        and recent_slope <= prior_slope * 0.25
        and recent_non_rising >= 2
    )


class VerticalGuardHistoricalTapeScenarios(unittest.TestCase):
    def test_interleaved_down_ticks_after_four_x_impulse_trigger(self):
        prices = [1.0, 1.3, 1.8, 2.5, 3.2, 4.1, 4.0, 4.05, 3.98, 4.02, 3.95, 3.9, 3.92]
        self.assertTrue(vertical_tape_risk(prices))

    def test_slow_grind_fade_after_four_x_impulse_triggers(self):
        prices = [1.0, 1.5, 2.0, 2.7, 3.4, 3.8, 3.9, 3.95, 3.98, 4.00, 4.005, 4.004, 4.004]
        self.assertTrue(vertical_tape_risk(prices))

    def test_ordinary_pause_without_prior_four_x_impulse_does_not_trigger(self):
        prices = [1.0, 1.3, 1.8, 2.2, 2.5, 2.8, 2.9, 2.91, 2.91, 2.92, 2.91, 2.91, 2.91]
        self.assertFalse(vertical_tape_risk(prices))

    def test_stale_tape_does_not_trigger(self):
        prices = [1.0, 1.5, 2.0, 2.7, 3.4, 3.8, 3.9, 4.1, 4.0, 4.05, 3.98, 4.02, 3.95]
        self.assertFalse(vertical_tape_risk(prices, received_age_seconds=11))

    def test_incomplete_tape_does_not_trigger(self):
        self.assertFalse(vertical_tape_risk([1.0, 2.0, 3.0, 4.0]))


if __name__ == "__main__":
    unittest.main()
