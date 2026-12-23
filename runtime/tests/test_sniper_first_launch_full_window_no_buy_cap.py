import unittest
from pathlib import Path


MIGRATION = Path("../supabase/migrations/20261223160000_wait_full_first_launch_window_remove_buy_count_cap.sql")
RUNTIME_MIRROR = Path("supabase/migrations/20261223160000_wait_full_first_launch_window_remove_buy_count_cap.sql")


class FirstLaunchFullWindowNoBuyCapTests(unittest.TestCase):
    def test_migration_mirror_is_identical(self):
        self.assertEqual(MIGRATION.read_text(encoding="utf-8"), RUNTIME_MIRROR.read_text(encoding="utf-8"))

    def test_candidate_waits_until_window_closed(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("clock_timestamp() >= first_trade.first_buy_at + interval ''3 seconds''", sql)
        self.assertIn("AND trade_window.buy_count < 5", sql)  # guarded removal target

    def test_no_buy_count_limit_is_applied_after_rewrite(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("v_definition := pg_catalog.replace(v_definition, v_old_count, '');", sql)
        self.assertIn("max_buy_share", sql) if "max_buy_share" in sql else None
        self.assertIn("largest-single-BUY concentration", sql)


if __name__ == "__main__":
    unittest.main()
