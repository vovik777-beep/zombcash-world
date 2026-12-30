"""Guard the deployed active-position RPC's absent route field."""
import unittest
from unittest.mock import patch

import sniper_live_engine as engine


class PreLaunchRunnerIdentityTests(unittest.TestCase):
    def row(self, **updates):
        row = {
            "history_entry_strategy": "pre_launch_entry",
            "net_pnl_pct": 12, "peak_net_pnl_pct": 20,
            "take_profit_pct": 12, "stop_loss_pct": 70,
            "max_slippage_bps": 300, "trailing_distance_pct": 8,
        }
        row.update(updates)
        return row

    def test_active_snapshot_without_route_uses_existing_runner(self):
        for row in (self.row(), self.row(execution_route=None),
                    self.row(execution_route="shrine"),
                    self.row(history_entry_strategy=None,
                             source_attribution={"strategy": "pre_launch_entry"})):
            with self.subTest(row=row), patch.object(
                engine, "experimental_runner_enabled", return_value=False
            ), patch.object(engine, "runner_price_exit_reason", return_value="profit_lock") as runner:
                self.assertEqual(engine._live_price_exit_reason(row, stage=0, staged=True), "profit_lock")
                runner.assert_called_once()
                self.assertEqual(runner.call_args.kwargs["route"], row.get("execution_route") or "")
                self.assertEqual(runner.call_args.kwargs["take_profit"], 12)

    def test_no_durable_stage_state_preserves_legacy_behavior(self):
        with patch.object(engine, "runner_price_exit_reason") as runner:
            self.assertEqual(engine._live_price_exit_reason(self.row(), stage=0, staged=False), "take_profit")
            runner.assert_not_called()

    def test_unattributed_or_other_strategy_does_not_inherit_prelaunch_runner(self):
        with patch.object(engine, "experimental_runner_enabled", return_value=True), patch.object(
            engine, "runner_price_exit_reason"
        ) as runner:
            for strategy in (None, "first_launch", "boost_listing"):
                row = self.row(history_entry_strategy=strategy, execution_route="shrine")
                self.assertEqual(engine._live_price_exit_reason(row, stage=0, staged=True), "take_profit_stage_1")
            runner.assert_not_called()


if __name__ == "__main__":
    unittest.main()
