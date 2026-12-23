import unittest
from pathlib import Path


MIGRATION = Path("../supabase/migrations/20261223180000_flash_dump_absolute_10_sol.sql")
RUNTIME_MIRROR = Path("supabase/migrations/20261223180000_flash_dump_absolute_10_sol.sql")


class FlashDumpAbsoluteThresholdMigrationTests(unittest.TestCase):
    def test_migration_mirror_is_identical(self):
        self.assertEqual(MIGRATION.read_text(encoding="utf-8"), RUNTIME_MIRROR.read_text(encoding="utf-8"))

    def test_creator_and_ratio_triggers_are_removed(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("v_creator_block", sql)
        self.assertIn("v_flow_old", sql)
        self.assertIn("2.0*greatest(flow.buy_sol,0.001)", sql)
        self.assertIn("l.creator", sql)
        self.assertIn("sniper.launches", sql)

    def test_absolute_ten_sol_threshold_and_mark_guard_are_preserved(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("WHERE flow.sell_sol>=10.0", sql)
        self.assertIn("max(m.price_sol)*0.90", sql)
        self.assertIn("10%% mark guard changed", sql)


if __name__ == "__main__":
    unittest.main()
