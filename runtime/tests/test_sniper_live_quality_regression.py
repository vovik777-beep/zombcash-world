"""Regression tests for live quality, paid partials and flow-confirmed exits."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from sniper_live_engine import _early_weak_flow_exit, _live_price_exit_reason

NOW = datetime(2026, 12, 28, 19, 0, tzinfo=timezone.utc)
NEGATIVE = {"buy_count": 1, "unique_buyers": 1, "sell_count": 4,
            "buy_sol": 0.02, "sell_sol": 0.10, "first_price_sol": 1, "last_price_sol": 0.95}


class LiveQualityRegressionTests(unittest.TestCase):
    def row(self, **kw):
        row = {"execution_route": "pumpportal", "opened_at": (NOW-timedelta(seconds=50)).isoformat(),
               "last_mark_at": NOW.isoformat(), "net_pnl_pct": -4, "peak_net_pnl_pct": 2,
               "take_profit_pct": 12, "stop_loss_pct": 70, "max_slippage_bps": 0,
               "trailing_distance_pct": 9}
        row.update(kw)
        return row

    def test_early_exit_needs_fresh_mark_actual_negative_market_flow_and_no_early_peak(self):
        self.assertTrue(_early_weak_flow_exit(self.row(), NOW, NEGATIVE))
        self.assertFalse(_early_weak_flow_exit(self.row(), NOW, None))
        self.assertFalse(_early_weak_flow_exit(self.row(peak_net_pnl_pct=6), NOW, NEGATIVE))
        self.assertFalse(_early_weak_flow_exit(self.row(opened_at=(NOW-timedelta(seconds=15)).isoformat()), NOW, NEGATIVE))
        self.assertFalse(_early_weak_flow_exit(self.row(last_mark_at=(NOW-timedelta(seconds=11)).isoformat()), NOW, NEGATIVE))
        self.assertTrue(_early_weak_flow_exit(self.row(execution_route="jupiter"), NOW, NEGATIVE))
        self.assertFalse(_early_weak_flow_exit(self.row(execution_route="jupiter"), NOW, None))
        self.assertFalse(_early_weak_flow_exit(self.row(execution_route="jupiter", net_pnl_pct=2), NOW, NEGATIVE))

    def test_configured_first_target_and_hard_stop_remain_explicit(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(_live_price_exit_reason(self.row(net_pnl_pct=12,peak_net_pnl_pct=12),stage=0,staged=True), "take_profit_stage_1")
            self.assertEqual(_live_price_exit_reason(self.row(net_pnl_pct=6,peak_net_pnl_pct=12),stage=0,staged=True), "profit_lock")
            self.assertIsNone(_live_price_exit_reason(self.row(net_pnl_pct=-20,peak_net_pnl_pct=2),stage=0,staged=True))
            self.assertEqual(_live_price_exit_reason(self.row(net_pnl_pct=-70,peak_net_pnl_pct=2),stage=0,staged=True), "stop")
            self.assertIsNone(_live_price_exit_reason(self.row(net_pnl_pct=88,peak_net_pnl_pct=100),stage=2,staged=True))
            self.assertEqual(_live_price_exit_reason(self.row(net_pnl_pct=79,peak_net_pnl_pct=100),stage=2,staged=True), "trailing_profit_exit")
            self.assertEqual(_live_price_exit_reason(self.row(execution_route="jupiter",net_pnl_pct=12,peak_net_pnl_pct=12),stage=0,staged=True), "take_profit")
