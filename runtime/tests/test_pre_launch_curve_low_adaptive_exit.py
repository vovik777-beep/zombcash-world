from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "20261229130000_pre_launch_curve_low_adaptive_exit.sql"
ENGINE = (ROOT / "sniper_live_engine.py").read_text(encoding="utf-8")


class PreLaunchCurveLowAdaptiveExitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_entry_gate_uses_only_observed_post_create_tape(self):
        self.assertIn("t.event_at >= p.created_at - interval '1 second'", self.sql)
        self.assertIn("p.created_at + interval '10 seconds'", self.sql)
        self.assertIn("min(price_sol) AS low_price", self.sql)
        self.assertIn("ORDER BY event_at DESC, id DESC", self.sql)
        self.assertIn("s.last_price > s.low_price * 1.04", self.sql)
        self.assertIn("s.last_side <> 'buy'", self.sql)

    def test_entry_gate_fails_closed_for_stale_or_missing_tape(self):
        self.assertIn("waiting_for_trade_tape", self.sql)
        self.assertIn("trade_tape_stale", self.sql)
        self.assertIn("create_event_expired", self.sql)
        self.assertIn("CASE WHEN d.reason = 'curve_low_entry_ready' THEN 'allow' ELSE 'defer' END", self.sql)

    def test_deferred_claim_is_released_for_retry(self):
        self.assertIn("DELETE FROM sniper.pre_launch_create_claims", self.sql)
        self.assertIn("AND completed_at IS NULL", self.sql)
        self.assertIn("sniper_live_position_entry_strategies", self.sql)
        self.assertIn("p.status IN ('open', 'sell_pending')", self.sql)
        worker_start = ENGINE.index("async def pre_launch_entry_worker")
        worker_end = ENGINE.index("\ndef _effective_stop_loss_trigger_pct", worker_start)
        worker = ENGINE[worker_start:worker_end]
        self.assertIn('rpc/sniper_pre_launch_entry_price_gate', worker)
        self.assertIn('rpc/sniper_pre_launch_claim_release_diagnostic', ENGINE)
        self.assertIn('action="release"', worker)
        self.assertIn('if vertical_action == "defer_buy"', worker)
        self.assertIn('price_action != "allow"', worker)
        self.assertIn('rpc/sniper_live_position_entry_strategies', ENGINE)
        self.assertLess(worker.index('rpc/sniper_pre_launch_entry_price_gate'), worker.index('await submit_live_order('))

    def test_prelaunch_uses_staged_profit_protection_without_changing_other_lanes(self):
        self.assertIn('str(row.get("history_entry_strategy") or "") == "pre_launch_entry"', ENGINE)
        self.assertIn('runner_price_exit_reason(', ENGINE)
        # A Pre-Launch snapshot can omit the optional execution route.
        # Other lanes still require their explicit opt-in and supported route;
        # test_prelaunch_runner_strategy_identity exercises this behavior.
        self.assertIn('staged and (is_prelaunch or (experimental_runner_enabled() and runner_route_supported))', ENGINE)
        self.assertIn('fresh_row["history_entry_strategy"] = row["history_entry_strategy"]', ENGINE)


if __name__ == "__main__":
    unittest.main()
