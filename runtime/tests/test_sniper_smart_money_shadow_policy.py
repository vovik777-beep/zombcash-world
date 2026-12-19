import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from smart_money_shadow_policy import calculate_shadow_pnl, evaluate_shadow_exit


class SmartMoneyShadowPolicyTests(unittest.TestCase):
    def test_fee_adjusted_pnl_charges_both_sides(self):
        raw, net = calculate_shadow_pnl(1.0, 1.5)
        self.assertAlmostEqual(raw, 50.0)
        self.assertAlmostEqual(net, (1.5 * 0.99 * 0.99 - 1.0) * 100.0)

    def test_stop_loss_triggers_at_minus_30_net(self):
        price = 0.70 / (0.99 ** 2)
        result = evaluate_shadow_exit(1.0, price, 1.0)
        self.assertAlmostEqual(result["net_pnl_pct"], -30.0, places=8)
        self.assertEqual(result["exit_reason"], "stop_loss")

    def test_take_profit_threshold_arms_trailing_instead_of_direct_exit(self):
        price = 1.30 / (0.99 ** 2)
        result = evaluate_shadow_exit(1.0, price, price)
        self.assertAlmostEqual(result["net_pnl_pct"], 30.0, places=8)
        self.assertTrue(result["trailing_armed"])
        self.assertIsNone(result["exit_reason"])
        self.assertAlmostEqual(result["trailing_stop_price"], price * 0.85)

    def test_trailing_stop_is_15_percent_below_peak(self):
        result = evaluate_shadow_exit(1.0, 1.70, 2.0, True)
        self.assertAlmostEqual(result["trailing_stop_price"], 1.70)
        self.assertEqual(result["exit_reason"], "trailing_stop")

    def test_peak_only_moves_up_and_position_can_remain_open(self):
        result = evaluate_shadow_exit(1.0, 1.80, 2.0, True)
        self.assertEqual(result["peak_price"], 2.0)
        self.assertIsNone(result["exit_reason"])

    def test_trailing_is_not_armed_below_take_profit_threshold(self):
        result = evaluate_shadow_exit(1.0, 1.10, 1.10, False)
        self.assertFalse(result["trailing_armed"])
        self.assertIsNone(result["trailing_stop_price"])
        self.assertIsNone(result["exit_reason"])

    def test_invalid_prices_and_fees_are_rejected(self):
        for args in ((0, 1), (1, 0), (1, 1, 1.0), (1, 1, -0.01)):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    calculate_shadow_pnl(*args)


if __name__ == "__main__":
    unittest.main()
