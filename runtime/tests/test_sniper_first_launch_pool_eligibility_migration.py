import unittest
from pathlib import Path


MIGRATION = Path("../supabase/migrations/20261223153000_allow_first_launch_without_pool_field.sql")
RUNTIME_MIRROR = Path("supabase/migrations/20261223153000_allow_first_launch_without_pool_field.sql")


class FirstLaunchPoolEligibilityMigrationTests(unittest.TestCase):
    def test_migration_mirror_is_identical(self):
        self.assertEqual(MIGRATION.read_text(encoding="utf-8"), RUNTIME_MIRROR.read_text(encoding="utf-8"))

    def test_migration_removes_only_the_pool_presence_predicate(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("sniper.first_launch_buy_candidates()", sql)
        self.assertIn("l.pool=''pump''", sql)
        self.assertIn("first_launch_buy_candidates pool predicate shape changed", sql)
        self.assertNotIn("DROP FUNCTION", sql)


if __name__ == "__main__":
    unittest.main()
