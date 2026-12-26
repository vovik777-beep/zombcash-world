import pathlib
import unittest


class PreLaunchIngestFreshnessTests(unittest.TestCase):
    def test_upsert_rejects_old_timestamps_instead_of_refreshing_them(self):
        migration = pathlib.Path(__file__).parents[2] / "supabase" / "migrations" / "20261225005000_pre_launch_reject_stale_at_ingest.sql"
        sql = migration.read_text(encoding="utf-8").lower()

        self.assertIn("p_received_at_ms < (extract(epoch from v_now - interval '15 seconds') * 1000)::bigint", sql)
        self.assertIn("'reason','stale_over_15s'", sql)
        self.assertIn("else to_timestamp(p_received_at_ms::double precision/1000)", sql)
        self.assertNotIn("else clock_timestamp() end", sql)

    def test_confirmation_cannot_promote_an_expired_observed_event(self):
        migration = pathlib.Path(__file__).parents[2] / "supabase" / "migrations" / "20261225005000_pre_launch_reject_stale_at_ingest.sql"
        sql = migration.read_text(encoding="utf-8").lower()

        self.assertIn("when e.received_at >= clock_timestamp() - interval '15 seconds' then p_status", sql)
        self.assertIn("else 'rejected'", sql)
        self.assertIn("then 'stale_over_15s'", sql)

    def test_canonical_ingest_migration_preserves_all_source_and_freshness_guards(self):
        migration = pathlib.Path(__file__).parents[2] / "supabase" / "migrations" / "20261227160000_pre_launch_restore_ingest_contract.sql"
        sql = migration.read_text(encoding="utf-8").lower()

        self.assertIn("'pumpportal'", sql)
        self.assertIn("'shredstream','yellowstone','pumpdev','pumpportal','shrine'", sql)
        self.assertIn("p_received_at_ms < (extract(epoch from v_now - interval '15 seconds') * 1000)::bigint", sql)
        self.assertIn("p_received_at_ms > (extract(epoch from v_now + interval '10 seconds') * 1000)::bigint", sql)
        self.assertIn("'reason','stale_over_15s'", sql)
        self.assertIn("else to_timestamp(p_received_at_ms::double precision/1000)", sql)
        self.assertIn("is distinct from sniper.pre_launch_create_events.attribution", sql)

    def test_read_only_selectors_return_original_receive_time_without_polling_updates(self):
        migration = pathlib.Path(__file__).parents[2] / "supabase" / "migrations" / "20261227161000_pre_launch_read_only_bounded_selectors.sql"
        sql = migration.read_text(encoding="utf-8").lower()

        self.assertIn("sniper_pre_launch_create_pending_v2", sql)
        self.assertIn("sniper_pre_launch_ready_targets_v2", sql)
        self.assertGreaterEqual(sql.count("received_at_ms bigint"), 2)
        self.assertGreaterEqual(sql.count("extract(epoch from e.received_at) * 1000"), 2)
        self.assertGreaterEqual(sql.count("received_at >= clock_timestamp()-interval '15 seconds'"), 2)
        self.assertIn("limit greatest(1,least(coalesce(p_limit,20),20))", sql)
        self.assertNotIn("update sniper.pre_launch_create_events", sql)


if __name__ == "__main__":
    unittest.main()
