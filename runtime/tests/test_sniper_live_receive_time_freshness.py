from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase"
    / "migrations"
    / "20261204100000_sniper_live_entry_receive_time_freshness.sql"
).read_text(encoding="utf-8")


class SniperLiveReceiveTimeFreshnessTests(unittest.TestCase):
    def test_live_candidate_freshness_uses_ingestion_clock(self):
        self.assertIn(
            "stats.last_received_at >= pg_catalog.now() - interval '30 seconds'",
            MIGRATION,
        )
        self.assertNotIn(
            "stats.last_event_at >= pg_catalog.now() - interval '30 seconds'",
            MIGRATION,
        )

    def test_recent_momentum_uses_received_at_not_delayed_event_clock(self):
        self.assertGreaterEqual(
            MIGRATION.count("t.received_at >= pg_catalog.now() - interval '15 seconds'"),
            4,
        )
        self.assertNotIn(
            "t.event_at >= pg_catalog.now() - interval '15 seconds'",
            MIGRATION,
        )

    def test_launch_window_and_price_risk_guards_remain(self):
        self.assertIn("t.event_at >= l.event_at", MIGRATION)
        self.assertIn("t.event_at <= l.event_at + pg_catalog.make_interval(secs => s.buy_window_seconds)", MIGRATION)
        self.assertIn("stats.distinct_buyers >= 3", MIGRATION)
        self.assertIn("stats.buy_sol > stats.sell_sol", MIGRATION)
        self.assertIn("stats.last_price <= stats.first_price * 1.25", MIGRATION)
        self.assertIn("stats.last_price >= stats.peak_price * 0.90", MIGRATION)
        self.assertIn("s.max_open_positions", MIGRATION)
        self.assertIn("s.max_daily_loss_sol", MIGRATION)


if __name__ == "__main__":
    unittest.main()
