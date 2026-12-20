from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]
MIGRATION = (
    ROOT
    / "supabase"
    / "migrations"
    / "20261220201500_sniper_live_health_enforce_smart_money_isolation.sql"
).read_text(encoding="utf-8")
ENGINE = (ROOT / "runtime" / "sniper_live_engine.py").read_text(encoding="utf-8")


class SniperLiveSmartMoneyIsolationTests(unittest.TestCase):
    def test_health_rpc_requires_smart_money_isolation(self):
        self.assertIn("sniper_live_entry_candidates_mux()", MIGRATION)
        self.assertIn("sniper_live_smart_money_entry_candidates", MIGRATION)
        self.assertIn("smart_money_isolated", MIGRATION)
        self.assertIn("v_smart_money_isolated", MIGRATION)

    def test_live_entry_worker_fails_closed_when_mux_is_not_isolated(self):
        self.assertIn('"smart_money_isolated"', ENGINE)
        self.assertIn("LIVE_ENTRY_DATABASE_CHECKS", ENGINE)


if __name__ == "__main__":
    unittest.main()
