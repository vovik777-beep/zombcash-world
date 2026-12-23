import unittest
from pathlib import Path


MIGRATION = Path("../supabase/migrations/20261223170000_first_launch_creator_buy_volume_under_one_sol.sql")
RUNTIME_MIRROR = Path("supabase/migrations/20261223170000_first_launch_creator_buy_volume_under_one_sol.sql")


class FirstLaunchCreatorBuyVolumeTests(unittest.TestCase):
    def test_migration_mirror_is_identical(self):
        self.assertEqual(MIGRATION.read_text(encoding="utf-8"), RUNTIME_MIRROR.read_text(encoding="utf-8"))

    def test_creator_volume_is_aggregated_over_full_three_second_window(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("t.trader=l.creator", sql)
        self.assertIn("t.event_at <= first_trade.first_buy_at + interval ''3 seconds''", sql)
        self.assertIn("GROUP BY t.signature", sql)
        self.assertIn("sum(dev_signature_buys.signature_sol)", sql)
        self.assertIn("), 0) < 1.0", sql)

    def test_existing_concentration_rule_is_preserved(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("AND concentration.max_buy_share <= 0.50", sql)
        self.assertIn("v_old text", sql)


if __name__ == "__main__":
    unittest.main()
