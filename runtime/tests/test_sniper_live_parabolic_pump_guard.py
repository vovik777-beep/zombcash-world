from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase"
    / "migrations"
    / "20261204133000_sniper_live_parabolic_pump_entry_guard.sql"
).read_text(encoding="utf-8")


class SniperLiveParabolicPumpGuardTests(unittest.TestCase):
    def test_requires_more_independent_buyers_and_volume_dominance(self):
        self.assertIn("stats.buy_count >= greatest(4, s.min_buy_count)", MIGRATION)
        self.assertIn("stats.distinct_buyers >= 4", MIGRATION)
        self.assertIn("stats.buy_count >= stats.sell_count * 2", MIGRATION)
        self.assertIn("stats.buy_sol >= greatest(stats.sell_sol * 1.50, 0.05)", MIGRATION)

    def test_caps_total_launch_window_appreciation_and_peak_drawdown(self):
        self.assertIn("stats.last_price <= stats.first_price * 1.40", MIGRATION)
        self.assertIn("max(t.price_sol) * 0.85", MIGRATION)

    def test_tightens_short_window_spike_guard(self):
        self.assertIn("'* 1.15'", MIGRATION)

    def test_only_replaces_live_candidate_function(self):
        self.assertIn("public.sniper_live_entry_candidates()", MIGRATION)
        self.assertNotIn("UPDATE sniper.positions", MIGRATION)
        self.assertNotIn("UPDATE sniper.live_orders", MIGRATION)


if __name__ == "__main__":
    unittest.main()
