import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "20261224210000_fix_first_launch_70pct_health_assertion.sql"
MIRROR = ROOT.parent / "supabase" / "migrations" / "20261224210000_fix_first_launch_70pct_health_assertion.sql"


class FirstLaunch70PctHealthValidatorMigrationTests(unittest.TestCase):
    def test_runtime_and_root_migration_mirrors_are_identical(self):
        self.assertEqual(MIGRATION.read_text(encoding="utf-8"), MIRROR.read_text(encoding="utf-8"))

    def test_only_readiness_literal_is_updated(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("public.sniper_live_engine_health()", sql)
        self.assertIn("v_old constant text := '''0.50'''", sql)
        self.assertIn("v_new constant text := '''0.70'''", sql)
        self.assertIn("v_count = 1", sql)
        self.assertIn("ELSIF v_count = 0 AND position(v_new in v_definition) > 0", sql)
        self.assertIn("refusing unrelated function replacement", sql)
        self.assertNotIn("sniper.first_launch_buy_candidates()", sql)


if __name__ == "__main__":
    unittest.main()
