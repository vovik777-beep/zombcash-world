from pathlib import Path
import unittest

class SniperLiveSellReconciliationAdvisoryLockMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.migration = (Path(__file__).resolve().parents[1] / "supabase" / "migrations" / "20261228235000_sniper_live_sell_reconciliation_advisory_lock.sql").read_text(encoding="utf-8")

    def test_same_transaction_lock_is_used_by_all_three_paths(self):
        self.assertEqual(self.migration.count("pg_catalog.pg_advisory_xact_lock("), 3)
        self.assertEqual(self.migration.count("pg_catalog.hashtextextended("), 3)
        self.assertEqual(self.migration.count("v_lock_telegram_id::text || '':'' || v_lock_wallet_id::text || '':'' || v_lock_mint"), 3)

    def test_confirmation_acquires_lock_before_order_row_lock(self):
        s=self.migration.split("d := pg_catalog.pg_get_functiondef('public.sniper_live_order_transition",1)[1].split("d:=pg_catalog.pg_get_functiondef('public.sniper_live_position_apply_fill",1)[0]
        self.assertLess(s.index("pg_catalog.pg_advisory_xact_lock"), s.index("for update;"))

    def test_fill_acquires_lock_before_order_row_lock(self):
        s=self.migration.split("d:=pg_catalog.pg_get_functiondef('public.sniper_live_position_apply_fill",1)[1].split("d:=pg_catalog.pg_get_functiondef('public.sniper_live_position_close_external_zero_balance",1)[0]
        self.assertLess(s.index("pg_catalog.pg_advisory_xact_lock"), s.index("FOR UPDATE"))

    def test_external_close_acquires_lock_before_order_row_lock(self):
        s=self.migration.split("d:=pg_catalog.pg_get_functiondef('public.sniper_live_position_close_external_zero_balance",1)[1]
        self.assertLess(s.index("pg_catalog.pg_advisory_xact_lock"), s.index("FOR UPDATE"))
        self.assertIn("live_position_identity_changed_during_reconciliation", s)

if __name__ == "__main__":
    unittest.main()
