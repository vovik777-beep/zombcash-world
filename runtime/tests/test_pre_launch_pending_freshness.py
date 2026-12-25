import pathlib
import unittest


class PreLaunchPendingFreshnessTests(unittest.TestCase):
    def test_pending_rpc_expires_stale_events_and_only_returns_fresh_events(self):
        migration = pathlib.Path(__file__).parents[2] / "supabase" / "migrations" / "20261225140000_pre_launch_drop_stale_create_events.sql"
        sql = migration.read_text(encoding="utf-8").lower()

        self.assertIn("e.status = 'observed'", sql)
        self.assertIn("e.received_at < clock_timestamp() - interval '15 seconds'", sql)
        self.assertIn("confirmation_error = 'stale_over_15s'", sql)
        self.assertIn("e.received_at >= clock_timestamp() - interval '15 seconds'", sql)
        self.assertIn("order by e.received_at desc, e.id desc", sql)
        self.assertIn("limit greatest(1, least(coalesce(p_limit, 100), 100))", sql)


if __name__ == "__main__":
    unittest.main()
