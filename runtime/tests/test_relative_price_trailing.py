from unittest import TestCase
from unittest.mock import patch

from sniper_experimental_policy import relative_runner_retraced, runner_price_exit_reason
from sniper_live_engine import _live_price_exit_reason


class RelativePriceTrailingTests(TestCase):
    def evaluate(self, mark, high=10.0, entry=1.0, net=450.0, peak=500.0, stage=2, **kwargs):
        return runner_price_exit_reason(
            net_pct=net, peak=peak, take_profit=12, hard_stop=70,
            trailing=8, route="pump", stage=stage, mark_price=mark,
            peak_mark_price=high, entry_price=entry, **kwargs,
        )

    def test_tenfold_runner_is_not_cut_by_ordinary_pullback(self):
        self.assertIsNone(self.evaluate(9.5))
        self.assertIsNone(self.evaluate(8.01))
        self.assertEqual(self.evaluate(8), "trailing_profit_exit")

    def test_relative_distance_at_double(self):
        self.assertIsNone(self.evaluate(1.8, high=2, entry=1, net=50, peak=100))
        self.assertEqual(self.evaluate(1.76, high=2, entry=1, net=50, peak=100),
                         "trailing_profit_exit")

    def test_partial_sales_do_not_change_price_retracement(self):
        # Identical prices, very different realized/cumulative P&L.
        self.assertIsNone(self.evaluate(9.0, net=100, peak=500))
        self.assertIsNone(self.evaluate(9.0, net=480, peak=500))
        self.assertEqual(self.evaluate(8.0, net=100, peak=500), "trailing_profit_exit")
        self.assertEqual(self.evaluate(8.0, net=480, peak=500), "trailing_profit_exit")

    def test_tiny_token_price_and_new_high(self):
        self.assertFalse(relative_runner_retraced(mark_price=9e-12, peak_mark_price=1e-11,
                         entry_price=1e-12, base_distance=8))
        self.assertTrue(relative_runner_retraced(mark_price=8e-12, peak_mark_price=1e-11,
                        entry_price=1e-12, base_distance=8))
        self.assertFalse(relative_runner_retraced(mark_price=11, peak_mark_price=10,
                         entry_price=1, base_distance=8))

    def test_missing_and_invalid_watermark_preserve_previous_protection(self):
        for mark, high in ((9, None), (None, 10), (0, 10), (float("nan"), 10),
                           (9, float("inf"))):
            with self.subTest(mark=mark, high=high):
                self.assertEqual(self.evaluate(mark, high=high), "trailing_profit_exit")
        self.assertIsNone(self.evaluate(9, high=None, net=490, peak=500))

    def test_hard_stop_profit_floor_and_partial_targets_unchanged(self):
        self.assertEqual(self.evaluate(9.5, net=-70), "stop")
        self.assertEqual(self.evaluate(9.5, net=12), "trailing_profit_exit")
        self.assertEqual(self.evaluate(9.5, net=12, stage=0), "take_profit_stage_1")
        self.assertEqual(self.evaluate(9.5, net=25, stage=1), "take_profit_stage_2")

    def test_active_snapshot_route_missing_and_shrine(self):
        row = dict(history_entry_strategy="pre_launch_entry", net_pnl_pct=450,
                   peak_net_pnl_pct=500, take_profit_pct=12, stop_loss_pct=70,
                   max_slippage_bps=300, trailing_distance_pct=8, entry_price=1,
                   last_mark_price=9.5, peak_mark_price=10)
        with patch.dict("os.environ", {"SNIPER_EXPERIMENTAL_EXIT_RUNNER": "0"}):
            for route in (None, "shrine", "pumpportal"):
                with self.subTest(route=route):
                    row.update(execution_route=route, last_mark_price=9.5)
                    self.assertIsNone(_live_price_exit_reason(row, stage=2, staged=True))
                    row["last_mark_price"] = 8.0
                    self.assertEqual(_live_price_exit_reason(row, stage=2, staged=True), "trailing_profit_exit")
            row.update(history_entry_strategy="first_launch", execution_route="pump",
                       last_mark_price=9.5)
            self.assertIsNone(_live_price_exit_reason(row, stage=2, staged=True))
            row["last_mark_price"] = 8.0
            self.assertEqual(_live_price_exit_reason(row, stage=2, staged=True), "trailing_profit_exit")
            row.update(history_entry_strategy="pre_launch_entry", execution_route="shrine")
            self.assertEqual(_live_price_exit_reason(row, stage=2, staged=False), "take_profit")
