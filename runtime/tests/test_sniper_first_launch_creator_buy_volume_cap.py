import unittest
from pathlib import Path


MIGRATION = Path("../supabase/migrations/20261223170000_first_launch_creator_buy_volume_cap_3_sol.sql")
RUNTIME_MIRROR = Path("supabase/migrations/20261223170000_first_launch_creator_buy_volume_cap_3_sol.sql")


class FirstLaunchCreatorBuyVolumeCapTests(unittest.TestCase):
    def test_migration_mirror_is_identical(self):
        self.assertEqual(MIGRATION.read_text(encoding="utf-8"), RUNTIME_MIRROR.read_text(encoding="utf-8"))

    def test_uses_cumulative_creator_volume_and_deduplicates_signatures(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("t.trader=l.creator", sql)
        self.assertIn("sum(dev_signature_buys.signature_sol)", sql)
        self.assertIn("GROUP BY t.signature", sql)
        self.assertIn("<= 3::numeric", sql)

    def test_fails_closed_for_missing_creator_buy_amount(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("HAVING max(t.sol_amount) IS NULL OR max(t.sol_amount) <= 0", sql)


if __name__ == "__main__":
    unittest.main()
