from unittest import TestCase
from unittest.mock import patch

from sniper_experimental_policy import (
    experimental_entry_enabled, experimental_runner_enabled, runner_price_exit_reason,
)


class ExperimentalRunnerTests(TestCase):
    def evaluate(self, net, peak, stage=0, route="pump", tp=12, stop=70, trailing=9):
        return runner_price_exit_reason(
            net_pct=net, peak=peak, take_profit=tp, hard_stop=stop,
            trailing=trailing, route=route, stage=stage,
        )

    def test_runner_off_and_no_double_lot_on_by_default(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertFalse(experimental_runner_enabled())
            self.assertTrue(experimental_entry_enabled())
        with patch.dict("os.environ", {"SNIPER_EXPERIMENTAL_EXIT_RUNNER": "true"}, clear=True):
            self.assertTrue(experimental_runner_enabled())
        with patch.dict("os.environ", {"SNIPER_ENABLE_LEGACY_GECKO_GMGN_DOUBLE_LOT": "1"}, clear=True):
            self.assertFalse(experimental_entry_enabled())

    def test_no_hidden_20_percent_stop(self):
        for net in (-19, -20, -35, -50, -69):
            self.assertIsNone(self.evaluate(net, 2, stop=70), net)
        self.assertEqual(self.evaluate(-70, 2, stop=70), "stop")
        self.assertEqual(self.evaluate(-20, 2, stop=20), "stop")
        self.assertIsNone(self.evaluate(-30, 0, route="jupiter", stop=100))

    def test_configured_tighter_stop_is_preserved(self):
        self.assertEqual(self.evaluate(-7, 1, stop=7), "stop")

    def test_jupiter_stages_instead_of_full_take_profit(self):
        self.assertEqual(self.evaluate(10, 10, route="jupiter", tp=10), "take_profit_stage_1")
        self.assertEqual(self.evaluate(25, 25, stage=1, route="jupiter", tp=10), "take_profit_stage_2")

    def test_pump_first_and_second_stages(self):
        self.assertEqual(self.evaluate(12, 12), "take_profit_stage_1")
        self.assertEqual(self.evaluate(25, 25, stage=1), "take_profit_stage_2")

    def test_12pct_peak_is_protected_before_reversal(self):
        self.assertEqual(self.evaluate(3, 12, stage=0), "profit_lock")

    def test_profit_lock_before_second_stage(self):
        self.assertEqual(self.evaluate(20, 30, stage=0), "take_profit_stage_1")
        self.assertEqual(self.evaluate(9, 20, stage=1), "profit_lock")

    def test_runner_holds_strong_peak_and_trails(self):
        self.assertIsNone(self.evaluate(90, 100, stage=2))
        self.assertEqual(self.evaluate(80, 100, stage=2), "trailing_profit_exit")
        self.assertIsNone(self.evaluate(170, 200, stage=2))
        self.assertEqual(self.evaluate(160, 200, stage=2), "trailing_profit_exit")

    def test_no_nan_trigger(self):
        self.assertIsNone(self.evaluate(float("nan"), 100, stage=2))

class ExperimentalEngineIntegrationTests(TestCase):
    def test_legacy_and_experimental_jupiter_paths(self):
        from sniper_live_engine import _live_price_exit_reason
        row = {"execution_route":"jupiter", "take_profit_pct":10,
               "stop_loss_pct":100, "net_pnl_pct":10, "peak_net_pnl_pct":10,
               "trailing_distance_pct":9, "max_slippage_bps":300}
        with patch.dict("os.environ", {"SNIPER_EXPERIMENTAL_EXIT_RUNNER": "0"}):
            self.assertEqual(_live_price_exit_reason(row, stage=0, staged=True), "take_profit")
        with patch.dict("os.environ", {"SNIPER_EXPERIMENTAL_EXIT_RUNNER": "1"}):
            self.assertEqual(_live_price_exit_reason(row, stage=0, staged=True), "take_profit_stage_1")
            self.assertEqual(_live_price_exit_reason(row, stage=0, staged=False), "take_profit")
            row.update(net_pnl_pct=90, peak_net_pnl_pct=100)
            self.assertIsNone(_live_price_exit_reason(row, stage=2, staged=True))

    def test_combo_lot_and_priority_flag(self):
        from sniper_live_engine import _live_entry_lot_size, _candidate_request_priority
        row = {"source_keys":["geckoterminal_new_pools", "gmgn_cto"],
               "max_trade_sol":0.002, "execution_route":"jupiter"}
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(_live_entry_lot_size(row), 0.002)
            self.assertNotEqual(_candidate_request_priority(row), "buy_top")
        with patch.dict("os.environ", {"SNIPER_ENABLE_LEGACY_GECKO_GMGN_DOUBLE_LOT":"1"}, clear=True):
            self.assertEqual(_live_entry_lot_size(row), 0.002)
            self.assertEqual(_candidate_request_priority(row), "buy_top")
