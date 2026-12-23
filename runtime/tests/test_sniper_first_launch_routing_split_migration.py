import unittest
from pathlib import Path


MIGRATION = Path("../supabase/migrations/20261223143000_split_first_launch_from_legacy_pump.sql")
RUNTIME_MIRROR = Path("supabase/migrations/20261223143000_split_first_launch_from_legacy_pump.sql")


class FirstLaunchRoutingSplitMigrationTests(unittest.TestCase):
    def test_migration_mirror_is_identical(self):
        self.assertEqual(MIGRATION.read_text(encoding="utf-8"), RUNTIME_MIRROR.read_text(encoding="utf-8"))

    def test_shared_pump_candidate_rpc_uses_legacy_strategy(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("RETURN QUERY SELECT * FROM sniper.legacy_live_entry_candidates_before_first_buy();", sql)
        wrapper = sql.split("v_new := $new$", 1)[1].split("$new$;", 1)[0]
        self.assertNotIn("RETURN QUERY SELECT * FROM sniper.first_launch_buy_candidates();", wrapper)

    def test_mux_keeps_standard_lane_order_and_freshest_pump_first(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("v_new := 'row_number() OVER (ORDER BY p.entry_at DESC, p.mint) AS ordinality';", sql)
        self.assertIn("v_new := '1 AS route_priority';", sql)

    def test_order_prepare_only_uses_accelerated_gate_for_a_qualified_first_launch(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("AND EXISTS (", sql)
        self.assertIn("SELECT 1 FROM sniper.first_launch_buy_candidates() c", sql)
        self.assertIn("Standard Pump and DEX entries retain the normal latest-BUY/sell-pressure gate.", sql)
        self.assertIn("live_entry_sell_pressure", sql)


if __name__ == "__main__":
    unittest.main()
