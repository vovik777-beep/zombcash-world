from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase"
    / "migrations"
    / "20261204230000_sniper_live_adaptive_entry_momentum.sql"
).read_text(encoding="utf-8")


class SniperLiveAdaptiveEntryFilterTests(unittest.TestCase):
    def test_freshness_uses_newest_ingestion_independent_of_event_order(self):
        self.assertIn("max(t.received_at) AS last_received_at", MIGRATION)
        self.assertNotIn("array_agg(t.received_at ORDER BY t.event_at DESC", MIGRATION)

    def test_evaluates_launches_during_the_active_buy_window(self):
        self.assertIn("l.event_at >= pg_catalog.now() - pg_catalog.make_interval(secs => s.buy_window_seconds)", MIGRATION)
        self.assertIn("l.event_at <= pg_catalog.now()", MIGRATION)
        self.assertNotIn("l.event_at <= pg_catalog.now() - pg_catalog.make_interval(secs => s.buy_window_seconds)", MIGRATION)

    def test_removes_redundant_full_window_price_ceiling(self):
        self.assertNotIn("stats.last_price <= stats.first_price * 1.25", MIGRATION)

    def test_keeps_short_window_risk_guards(self):
        self.assertIn("ORDER BY t.received_at DESC, t.id DESC", MIGRATION)
        self.assertIn("* 1.25", MIGRATION)
        self.assertIn("max(t.price_sol) * 0.90", MIGRATION)
        self.assertIn("stats.distinct_buyers >= 3", MIGRATION)
        self.assertIn("stats.buy_sol > stats.sell_sol", MIGRATION)
        self.assertIn("s.max_open_positions", MIGRATION)
        self.assertIn("s.max_daily_loss_sol", MIGRATION)


if __name__ == "__main__":
    unittest.main()
