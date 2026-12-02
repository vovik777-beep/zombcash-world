from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase"
    / "migrations"
    / "20261203190000_sniper_adaptive_trailing_take_profit.sql"
).read_text(encoding="utf-8")


class SniperAdaptiveTrailingMigrationTests(unittest.TestCase):
    def test_adaptive_distance_bands_and_activation(self):
        self.assertIn("WHEN p_peak_net_pct >= 100 THEN 4::numeric", MIGRATION)
        self.assertIn("WHEN p_peak_net_pct >= 60 THEN 6::numeric", MIGRATION)
        self.assertIn("WHEN p_peak_net_pct >= 12 THEN 8::numeric", MIGRATION)
        self.assertIn("ELSE NULL::numeric", MIGRATION)

    def test_paper_engine_persists_peak_and_uses_trailing_exit(self):
        self.assertIn("peak_net_pnl_pct=v_peak", MIGRATION)
        self.assertIn("v_peak>=v_user.take_profit_pct", MIGRATION)
        self.assertIn("v_pct<=v_peak-v_trail_distance then 'trailing_stop'", MIGRATION)
        self.assertNotIn("v_pct>=v_user.take_profit_pct then 'target'", MIGRATION)
        self.assertIn("v_peak<v_user.take_profit_pct and v_position.last_movement_at", MIGRATION)

    def test_live_mark_persists_peak_and_open_positions_returns_trailing_distance(self):
        self.assertIn("peak_net_pnl_pct = greatest(coalesce(p.peak_net_pnl_pct,0)", MIGRATION)
        self.assertIn("p.peak_net_pnl_pct,public.sniper_adaptive_trailing_distance(p.peak_net_pnl_pct)", MIGRATION)
        self.assertIn("trailing_distance_pct numeric", MIGRATION)

    def test_live_readiness_fails_closed_without_trailing_tracking(self):
        self.assertIn("as trailing_exit_tracking", MIGRATION)
        self.assertIn("and trailing_exit_tracking", MIGRATION)

    def test_existing_open_positions_get_a_persistent_peak_baseline(self):
        self.assertIn("UPDATE sniper.paper_positions", MIGRATION)
        self.assertIn("UPDATE sniper.positions", MIGRATION)
        self.assertIn("peak_net_pnl_pct = greatest(0,coalesce(net_pnl_pct,0))", MIGRATION)

    def test_exit_reason_constraint_accepts_full_trailing_close(self):
        self.assertIn("'trailing_stop'::text", MIGRATION)
        self.assertIn("CHECK (exit_reason IS NULL OR exit_reason = ANY", MIGRATION)


if __name__ == "__main__":
    unittest.main()
