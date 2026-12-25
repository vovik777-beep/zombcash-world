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


if __name__ == "__main__":
    unittest.main()
