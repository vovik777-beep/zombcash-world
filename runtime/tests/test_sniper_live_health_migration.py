from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase"
    / "migrations"
    / "20261216145200_optimize_sniper_live_engine_health.sql"
).read_text(encoding="utf-8")


class SniperLiveHealthMigrationTests(unittest.TestCase):
    def test_health_rpc_uses_catalog_lookups_not_expensive_function_deparsing(self):
        self.assertIn("pg_catalog.pg_attribute", MIGRATION)
        self.assertIn("pg_catalog.pg_proc", MIGRATION)
        self.assertNotIn("information_schema.columns", MIGRATION)
        self.assertNotIn("pg_get_functiondef", MIGRATION)

    def test_all_live_entry_and_exit_safety_checks_are_preserved(self):
        for name in (
            "fill_ledger", "wallet_bound_orders", "cost_basis", "movement_tracking",
            "order_prepare", "order_transition", "order_wallet_secret", "fill_accounting",
            "price_marking", "fill_reconciliation", "unknown_order_reconciliation",
            "entry_candidates", "exit_monitoring", "exit_retry", "exit_attempt_recording",
            "trailing_exit_tracking", "entry_buy_count_filter", "entry_social_filter",
        ):
            self.assertIn(f"AS {name}", MIGRATION)

    def test_readiness_remains_fail_closed(self):
        self.assertIn("'ready'", MIGRATION)
        self.assertIn("AND entry_buy_count_filter", MIGRATION)
        self.assertIn("AND trailing_exit_tracking", MIGRATION)


if __name__ == "__main__":
    unittest.main()
