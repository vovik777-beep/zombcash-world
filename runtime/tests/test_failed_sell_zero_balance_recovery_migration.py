from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).parents[1]
    / "supabase"
    / "migrations"
    / "20261229093000_fix_failed_sell_zero_balance_recovery.sql"
).read_text(encoding="utf-8")


class FailedSellZeroBalanceRecoveryMigrationTests(unittest.TestCase):
    def test_failed_sell_recovery_does_not_require_last_exit_pointer(self):
        self.assertIn("p.telegram_id = o.telegram_id", MIGRATION)
        self.assertIn("p.wallet_id = o.wallet_id", MIGRATION)
        self.assertIn("p.mint = o.mint", MIGRATION)
        self.assertIn("newer_sell.created_at > o.created_at", MIGRATION)
        self.assertIn("p.quantity > 0", MIGRATION)

    def test_zero_balance_close_requires_no_newer_sell(self):
        self.assertIn("newer_sell.created_at > v_order.created_at", MIGRATION)
        self.assertIn("zero_balance_close_order_pointer_pattern_not_found", MIGRATION)
        self.assertIn("failed_signed_sell_join_pattern_not_found", MIGRATION)

    def test_migration_preserves_existing_safety_checks(self):
        self.assertIn("sniper_live_position_close_external_zero_balance", MIGRATION)
        self.assertIn("pg_catalog.pg_get_functiondef", MIGRATION)
        self.assertIn("EXECUTE v_def", MIGRATION)


if __name__ == "__main__":
    unittest.main()
