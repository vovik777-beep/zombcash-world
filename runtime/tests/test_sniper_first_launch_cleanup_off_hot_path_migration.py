from pathlib import Path
import unittest


class FirstLaunchCleanupOffHotPathTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        self.migration = (root / "supabase" / "migrations" /
            "20261226010000_sniper_first_launch_cleanup_off_hot_path.sql").read_text(encoding="utf-8")

    def test_retention_is_three_hours_and_bounded(self):
        self.assertIn("received_at < pg_catalog.clock_timestamp() - interval '3 hours'", self.migration)
        self.assertIn("LIMIT v_batch_size", self.migration)
        self.assertIn("FOR UPDATE SKIP LOCKED", self.migration)
        self.assertIn("greatest(1, least(coalesce(p_batch_size, 128), 512))", self.migration)

    def test_cleanup_is_scheduled_independently(self):
        self.assertIn("'sniper-first-launch-retention'", self.migration)
        self.assertIn("'*/5 * * * *'", self.migration)
        self.assertIn("sniper_first_launch_buys_prune(128)", self.migration)

    def test_capture_rpc_is_patched_not_replaced_or_changed_for_trading(self):
        self.assertIn("pg_get_functiondef(", self.migration)
        self.assertIn("first_launch_capture_prune_block_changed", self.migration)
        self.assertIn("Expiry runs independently via sniper_first_launch_buys_prune.", self.migration)
        self.assertNotIn("INSERT INTO sniper.live_orders", self.migration)
        self.assertNotIn("UPDATE sniper.positions", self.migration)

    def test_retry_worker_partial_index_is_narrow(self):
        self.assertIn("first_launch_buys_enrichment_due_idx", self.migration)
        self.assertIn("WHERE aggregator_at IS NULL AND enrichment_attempts < 4", self.migration)


if __name__ == "__main__":
    unittest.main()
