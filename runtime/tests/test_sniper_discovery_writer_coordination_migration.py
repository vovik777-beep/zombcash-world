from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "20261227100000_sniper_discovery_writer_coordination.sql"


class DiscoveryWriterCoordinationMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_ingest_uses_shared_transaction_lock_and_stable_mint_order(self):
        self.assertIn("pg_advisory_xact_lock_shared(83204926::bigint)", self.sql)
        self.assertIn("order by x.mint", self.sql.lower())

    def test_candidate_upsert_skips_recent_identical_updates(self):
        self.assertIn("current.last_seen_at < now() - interval '10 seconds'", self.sql)
        self.assertIn("current.source_details IS DISTINCT FROM (current.source_details || excluded.source_details)", self.sql)
        self.assertIn("current.source_keys IS DISTINCT FROM", self.sql)

    def test_metrics_refresh_updates_only_changed_rows(self):
        self.assertIn("c.independent_buyers_5m IS DISTINCT FROM", self.sql)
        self.assertIn("c.shadow_eligible IS DISTINCT FROM", self.sql)
        self.assertIn("c.shadow_score IS DISTINCT FROM", self.sql)
        self.assertIn("c.status IS DISTINCT FROM", self.sql)
        self.assertIn("discovery_stale_update_anchor_missing", self.sql)

    def test_duplicate_metrics_state_write_is_removed_without_rescheduling_cron(self):
        self.assertIn("discovery_refresh_duplicate_state_update_anchor_missing", self.sql)
        self.assertNotIn("cron.schedule", self.sql.lower())
        self.assertNotIn("cron.unschedule", self.sql.lower())

    def test_no_trading_rules_or_live_order_paths_are_changed(self):
        for forbidden in ("sniper_live_", "sniper_first_launch_", "sniper_trade_upsert"):
            self.assertNotIn(forbidden, self.sql)


if __name__ == "__main__":
    unittest.main()
