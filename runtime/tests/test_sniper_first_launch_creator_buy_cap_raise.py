import unittest
from pathlib import Path


MIGRATION = Path("../supabase/migrations/20261223173000_raise_first_launch_creator_buy_cap_to_3_sol.sql")
RUNTIME_MIRROR = Path("supabase/migrations/20261223173000_raise_first_launch_creator_buy_cap_to_3_sol.sql")


class FirstLaunchCreatorBuyCapRaiseTests(unittest.TestCase):
    def test_migration_mirror_is_identical(self):
        self.assertEqual(MIGRATION.read_text(encoding="utf-8"), RUNTIME_MIRROR.read_text(encoding="utf-8"))

    def test_replaces_existing_one_sol_limit_with_inclusive_three_sol_limit(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("must be < 1 SOL", sql)
        self.assertIn("must be <= 3 SOL", sql)
        self.assertIn("), 0) < 1.0", sql)
        self.assertIn("), 0) <= 3.0", sql)

    def test_guarded_replacement_refuses_unexpected_function_definition(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("Expected existing 1 SOL creator limit not found", sql)
        self.assertIn("pg_catalog.replace(v_definition, v_old_limit, v_new_limit)", sql)


if __name__ == "__main__":
    unittest.main()
