import pathlib
import unittest


ROOT = pathlib.Path(__file__).parents[2]


class PreLaunchFreshness30sTests(unittest.TestCase):
    def test_runtime_feed_and_capture_windows_are_30_seconds(self):
        feed = (ROOT / "runtime" / "sniper_launch_feed.py").read_text(encoding="utf-8")
        capture = (ROOT / "runtime" / "sniper_signal_capture.py").read_text(encoding="utf-8")
        shredstream = (ROOT / "runtime" / "pre_launch_shredstream.py").read_text(encoding="utf-8")

        self.assertIn("PRE_LAUNCH_FRESHNESS_MS = 30_000", feed)
        self.assertIn('result.get("reason") == "stale_over_30s"', feed)
        self.assertIn("PRE_LAUNCH_WINDOW_MS = 30_000", capture)
        self.assertIn("database's 30-second", shredstream)

    def test_migration_updates_every_live_prelaunch_freshness_gate(self):
        migration = (
            ROOT / "runtime" / "supabase" / "migrations"
            / "20261229140000_pre_launch_freshness_30s.sql"
        ).read_text(encoding="utf-8").lower()

        for function_name in (
            "sniper_pre_launch_create_upsert",
            "sniper_pre_launch_create_confirm",
            "sniper_pre_launch_create_pending",
            "sniper_pre_launch_ready_targets",
            "sniper_live_pre_launch_order_prepare",
            "sniper_pre_launch_create_events_prune",
            "sniper_pre_launch_entry_price_gate",
        ):
            self.assertIn(function_name, migration)

        self.assertIn("interval ''15 seconds''", migration)
        self.assertIn("interval ''30 seconds''", migration)
        self.assertIn("stale_over_30s", migration)
        self.assertIn("expected_window_count", migration)
        self.assertIn("expected_reason_count", migration)

    def test_separate_30_second_claim_lease_is_not_rewritten(self):
        migration = (
            ROOT / "runtime" / "supabase" / "migrations"
            / "20261229140000_pre_launch_freshness_30s.sql"
        ).read_text(encoding="utf-8").lower()
        self.assertIn("preserve the separate 30s claim/idempotency lease", migration)


if __name__ == "__main__":
    unittest.main()
