from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "20261229100000_pre_launch_entry_quality_guards.sql"
ENGINE = (ROOT / "sniper_live_engine.py").read_text(encoding="utf-8")


class PreLaunchEntryQualityMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_quality_gate_is_prelaunch_scoped_and_has_explicit_floors(self):
        self.assertIn("sniper.pre_launch_entry_flow_quality", self.sql)
        self.assertIn("q.independent_buyers_5s>=3", self.sql)
        self.assertIn("q.independent_buy_sol_3s>=1.0", self.sql)
        self.assertIn("q.independent_buy_sol_5s>=1.5", self.sql)
        self.assertIn("q.independent_buy_sol_5s>q.sell_sol_5s", self.sql)
        self.assertIn("q.top_wallet_share<=0.40", self.sql)
        self.assertNotIn("CREATE OR REPLACE FUNCTION sniper.live_entry_flow_quality", self.sql)

    def test_ready_targets_carries_market_snapshot_in_attribution(self):
        self.assertIn("'pre_launch_market_snapshot'", self.sql)
        self.assertIn("'independent_buyers_5s'", self.sql)
        self.assertIn("'independent_buy_sol_3s'", self.sql)
        self.assertIn("'independent_buy_sol_5s'", self.sql)
        self.assertIn("'sell_sol_5s'", self.sql)
        self.assertIn("'top_wallet_share'", self.sql)

    def test_last_moment_recheck_is_service_role_only(self):
        self.assertIn("public.sniper_pre_launch_entry_flow_check", self.sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_entry_flow_check(text,text)", self.sql)
        self.assertIn("TO service_role", self.sql)
        self.assertIn("REVOKE ALL ON FUNCTION public.sniper_pre_launch_entry_flow_check(text,text)", self.sql)

    def test_python_rechecks_flow_before_canonical_buy_handoff(self):
        start = ENGINE.index("async def pre_launch_entry_worker")
        end = ENGINE.index("\ndef _effective_stop_loss_trigger_pct", start)
        worker = ENGINE[start:end]
        check = worker.index('"rpc/sniper_pre_launch_entry_flow_check"')
        submit = worker.index("await submit_live_order(")
        self.assertLess(check, submit)
        self.assertIn("pre_launch_market_flow_allowed", worker)
        self.assertIn("build_pre_launch_market_snapshot", worker)
        self.assertIn('"pre_launch_market_snapshot"', worker)

    def test_scope_excludes_sell_and_other_strategy_functions(self):
        self.assertNotIn("sniper_live_position", self.sql)
        self.assertNotIn("trailing", self.sql.lower())
        self.assertNotIn("stop_loss", self.sql.lower())
        self.assertNotIn("UPDATE sniper.user_settings", self.sql)
        self.assertNotIn("UPDATE sniper.live_orders", self.sql)


if __name__ == "__main__":
    unittest.main()
