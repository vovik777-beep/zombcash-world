from pathlib import Path
import unittest


class FirstLaunchFreshnessMigrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        name = "20261226190000_first_launch_freshness_10s_20s.sql"
        self.primary = (root.parent / "supabase" / "migrations" / name).read_text(encoding="utf-8").lower()
        self.runtime = (root / "supabase" / "migrations" / name).read_text(encoding="utf-8").lower()

    def test_migration_mirror_is_identical(self):
        self.assertEqual(self.primary, self.runtime)

    def test_ingest_rejects_events_older_than_10s_and_allows_5s_future_skew(self):
        self.assertIn("clock_timestamp()-interval ''10 seconds''", self.primary)
        self.assertIn("clock_timestamp()+interval ''5 seconds''", self.primary)
        self.assertNotIn("clock_timestamp()-interval ''35 seconds''", self.primary)
        self.assertNotIn("clock_timestamp()+interval ''2 seconds''", self.primary)

    def test_candidate_requires_10s_event_and_20s_receipt_freshness(self):
        self.assertIn("f.event_at between pg_catalog.clock_timestamp()-interval ''10 seconds''", self.primary)
        self.assertIn("f.received_at between pg_catalog.clock_timestamp()-interval ''20 seconds''", self.primary)
        self.assertIn("f.received_at between pg_catalog.clock_timestamp()-interval ''20 seconds''", self.primary)
        self.assertIn("and pg_catalog.clock_timestamp()+interval ''5 seconds''", self.primary)

    def test_three_second_window_and_other_first_launch_gates_are_not_rewritten(self):
        self.assertIn("first_trade.first_buy_at + interval ''3 seconds''", self.primary)
        self.assertIn("concentration.max_buy_share <= 0.50", self.primary)
        self.assertIn("l.creator_buy_sol < 15.0", self.primary)
        self.assertNotIn("sniper_live_order_prepare", self.primary)
        self.assertNotIn("insert into sniper.live_orders", self.primary)


if __name__ == "__main__":
    unittest.main()
