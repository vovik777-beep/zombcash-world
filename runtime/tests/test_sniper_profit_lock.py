"""Regression: staged exits retain achieved-profit protection before stage two."""
import unittest

from sniper_live_engine import _live_price_exit_reason


class StagedProfitLockTests(unittest.TestCase):
    def row(self, net, peak, route="pump"):
        return {"execution_route": route, "net_pnl_pct": net,
                "peak_net_pnl_pct": peak, "take_profit_pct": 12,
                "stop_loss_pct": 60, "max_slippage_bps": 300,
                "trailing_distance_pct": 9}

    def test_missed_first_partial(self):
        self.assertEqual(_live_price_exit_reason(self.row(10, 31), stage=0, staged=True), "profit_lock")

    def test_first_stage_remainder(self):
        self.assertEqual(_live_price_exit_reason(self.row(13, 24), stage=1, staged=True), "profit_lock")

    def test_no_premature_exit_before_gain(self):
        self.assertIsNone(_live_price_exit_reason(self.row(-3, 11.9), stage=0, staged=True))
        self.assertEqual(_live_price_exit_reason(self.row(-3, 12), stage=0, staged=True), "profit_lock")

    def test_existing_stage_priority(self):
        self.assertEqual(_live_price_exit_reason(self.row(16, 16), stage=0, staged=True), "take_profit_stage_1")
        self.assertEqual(_live_price_exit_reason(self.row(26, 26), stage=1, staged=True), "take_profit_stage_2")

    def test_existing_runner_and_dex_rules(self):
        self.assertEqual(_live_price_exit_reason(self.row(18, 30), stage=2, staged=True), "trailing_profit_exit")
        self.assertEqual(_live_price_exit_reason(self.row(5, 31, "jupiter"), stage=0, staged=True), "profit_lock")
        self.assertIsNone(_live_price_exit_reason(self.row(5, 11.9, "jupiter"), stage=0, staged=True))
        self.assertEqual(_live_price_exit_reason(self.row(12, 31, "jupiter"), stage=0, staged=True), "take_profit")
