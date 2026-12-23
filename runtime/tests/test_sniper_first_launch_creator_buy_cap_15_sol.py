import unittest
from pathlib import Path


ROOT_MIGRATION = Path("../supabase/migrations/20261224090000_first_launch_creator_buy_cap_15_sol.sql")
RUNTIME_MIGRATION = Path("supabase/migrations/20261224090000_first_launch_creator_buy_cap_15_sol.sql")


class FirstLaunchCreatorBuyCap15SolTests(unittest.TestCase):
    def test_runtime_migration_mirror_is_identical(self):
        self.assertEqual(
            ROOT_MIGRATION.read_text(encoding="utf-8"),
            RUNTIME_MIGRATION.read_text(encoding="utf-8"),
        )

    def test_migration_changes_both_creator_spend_paths_to_15_sol(self):
        sql = ROOT_MIGRATION.read_text(encoding="utf-8")
        self.assertIn("l.creator_buy_sol < 17.0", sql)
        self.assertIn("l.creator_buy_sol < 15.0", sql)
        self.assertIn("), 0) < 17.0", sql)
        self.assertIn("), 0) < 15.0", sql)
        self.assertIn("sniper.first_launch_buy_candidates()", sql)

    def test_migration_fails_closed_when_expected_guards_are_missing(self):
        sql = ROOT_MIGRATION.read_text(encoding="utf-8")
        self.assertIn("creator_buy_sol 17 SOL guard not found", sql)
        self.assertIn("creator trade-history 17 SOL guard not found", sql)


if __name__ == "__main__":
    unittest.main()
