import unittest
from pathlib import Path


MIGRATION = Path("../supabase/migrations/20261223150000_fix_live_health_check_for_first_launch_split.sql")
RUNTIME_MIRROR = Path("supabase/migrations/20261223150000_fix_live_health_check_for_first_launch_split.sql")


class LiveHealthFirstLaunchSplitMigrationTests(unittest.TestCase):
    def test_migration_mirror_is_identical(self):
        self.assertEqual(MIGRATION.read_text(encoding="utf-8"), RUNTIME_MIRROR.read_text(encoding="utf-8"))

    def test_health_check_validates_separate_standard_and_accelerated_lanes(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("sniper.legacy_live_entry_candidates_before_first_buy()", sql)
        self.assertIn("sniper.first_launch_buy_candidates()", sql)
        self.assertIn("public.sniper_first_launch_event_candidates(jsonb,text)", sql)
        self.assertIn("'max_buy_share'", sql)
        self.assertIn("'0.50'", sql)
        self.assertIn("sniper.first_launch_buy_candidates()') = 0", sql)
        self.assertIn("sniper.first_launch_buy_candidates()') > 0", sql)

    def test_legacy_protections_remain_required(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("'s.min_buy_count') > 0", sql)
        self.assertIn("'s.buy_window_seconds') > 0", sql)
        self.assertIn("'t.trader IS DISTINCT FROM e.creator') > 0", sql)


if __name__ == "__main__":
    unittest.main()
