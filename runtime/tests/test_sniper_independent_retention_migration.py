from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase"
    / "migrations"
    / "20261220202000_sniper_independent_retention_jobs.sql"
).read_text(encoding="utf-8")


class SniperIndependentRetentionTests(unittest.TestCase):
    def test_market_data_retention_is_scheduled_outside_bot_lifecycle(self):
        self.assertIn("sniper-token-trades-retention", MIGRATION)
        self.assertIn("sniper-launches-retention", MIGRATION)
        self.assertIn("sniper-discovery-retention", MIGRATION)
        self.assertIn("cron.schedule", MIGRATION)

    def test_discovery_retention_is_bounded_and_preserves_live_data(self):
        self.assertIn("interval '7 days'", MIGRATION)
        self.assertIn("FOR UPDATE SKIP LOCKED", MIGRATION)
        self.assertIn("LIMIT v_batch_size", MIGRATION)
        self.assertNotIn("sniper.positions", MIGRATION)
        self.assertNotIn("sniper.live_orders", MIGRATION)


if __name__ == "__main__":
    unittest.main()
