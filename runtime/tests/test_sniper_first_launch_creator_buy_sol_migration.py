import unittest
from pathlib import Path


ROOT_MIGRATION = Path("../supabase/migrations/20261223180000_first_launch_creator_buy_sol.sql")
RUNTIME_MIGRATION = Path("supabase/migrations/20261223180000_first_launch_creator_buy_sol.sql")


class FirstLaunchCreatorBuySolMigrationTests(unittest.TestCase):
    def test_runtime_migration_mirror_is_identical(self):
        self.assertEqual(
            ROOT_MIGRATION.read_text(encoding="utf-8"),
            RUNTIME_MIGRATION.read_text(encoding="utf-8"),
        )

    def test_persists_creator_sol_spend_in_its_own_column(self):
        sql = ROOT_MIGRATION.read_text(encoding="utf-8")
        self.assertIn("ADD COLUMN IF NOT EXISTS creator_buy_sol numeric", sql)
        self.assertIn("creator_buy_sol=coalesce(excluded.creator_buy_sol", sql)
        self.assertIn("creatorBuySol", sql)
        self.assertIn("v_creator_buy_sol :=", sql)

    def test_candidate_gate_prefers_persisted_value_and_keeps_legacy_fallback(self):
        sql = ROOT_MIGRATION.read_text(encoding="utf-8")
        self.assertIn("l.creator_buy_sol > 0 AND l.creator_buy_sol < 17.0", sql)
        self.assertIn("), 0) < 17.0", sql)
        self.assertIn("l.creator_buy_sol IS NULL", sql)
        self.assertIn("sum(dev_signature_buys.signature_sol)", sql)

    def test_no_external_lookup_is_added_to_candidate_gate(self):
        sql = ROOT_MIGRATION.read_text(encoding="utf-8")
        self.assertNotIn("http", sql.lower())
        self.assertNotIn("net.http", sql.lower())


if __name__ == "__main__":
    unittest.main()
