from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = "20261229014000_fix_live_health_and_first_launch_window.sql"


class FirstLaunchFourSecondHealthContractTests(unittest.TestCase):
    def test_migration_mirrors_match(self):
        sql = (ROOT / "supabase" / "migrations" / MIGRATION).read_text()
        self.assertEqual(sql, (ROOT / "runtime" / "supabase" / "migrations" / MIGRATION).read_text())

    def test_health_validates_active_thresholds_and_independent_buy_quality(self):
        sql = (ROOT / "supabase" / "migrations" / MIGRATION).read_text()
        health = sql.split("$new$", 2)[1]
        for gate in (
            "concentration.max_buy_share <= 0.40",
            "first_trade.first_buy_at + interval ''4 seconds''",
            "quality.top_wallet_share <= 0.40",
            "quality.latest_trade_at >= pg_catalog.clock_timestamp()-interval ''4 seconds''",
            "quality.independent_buyers_5s >= 2",
            "quality.independent_buy_sol_5s > quality.sell_sol_5s",
            "quality.latest_trade_side=''buy''",
            "quality.latest_trade_trader IS DISTINCT FROM l.creator",
        ):
            self.assertIn(gate, health)
        self.assertNotIn("'0.50'", health)
        self.assertIn("IS DISTINCT FROM 'true'", sql)
        self.assertIn("refusing unrelated function replacement", sql)

    def test_runtime_observes_the_same_four_second_window(self):
        source = (ROOT / "runtime" / "sniper_live_engine.py").read_text()
        self.assertIn("window_deadline_ms = first_buy_at + 4000", source)
        self.assertIn("if remaining_ms > 0:", source)
        self.assertNotIn("window_deadline_ms = first_buy_at + 3000", source)
