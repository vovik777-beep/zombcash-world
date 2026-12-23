import unittest
from pathlib import Path


MIGRATION = Path("../supabase/migrations/20261223170000_reduce_flash_dump_sensitivity.sql")
RUNTIME_MIRROR = Path("supabase/migrations/20261223170000_reduce_flash_dump_sensitivity.sql")


class FlashDumpSensitivityMigrationTests(unittest.TestCase):
    def test_migration_mirror_is_identical(self):
        self.assertEqual(MIGRATION.read_text(encoding="utf-8"), RUNTIME_MIRROR.read_text(encoding="utf-8"))

    def test_migration_uses_guarded_exact_replacements(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("pg_catalog.pg_get_functiondef('public.sniper_live_flash_dump_mints()'::regprocedure)", sql)
        self.assertIn("t.sol_amount>=0.25", sql)
        self.assertIn("t.sol_amount>=0.50", sql)
        self.assertIn("WHERE flow.sell_sol>=0.20", sql)
        self.assertIn("WHERE flow.sell_sol>=0.30", sql)
        self.assertIn("flow.sell_sol>=1.5*greatest(flow.buy_sol,0.001)", sql)
        self.assertIn("flow.sell_sol>=2.0*greatest(flow.buy_sol,0.001)", sql)

    def test_mark_based_drawdown_guard_is_preserved(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("max(m.price_sol)*0.90", sql)
        self.assertIn("10%% mark guard changed", sql)


if __name__ == "__main__":
    unittest.main()
