from pathlib import Path
import unittest


class SniperLiveSellReconciliationAdvisoryLockMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261228235000_sniper_live_sell_reconciliation_advisory_lock.sql"
        ).read_text(encoding="utf-8")

    def _replacement_body(self, marker):
        # The first argument to pg_catalog.replace contains the old function
        # body, including its original FOR UPDATE. Assert ordering only inside
        # the replacement body that is actually installed.
        section = self.migration.split(marker, 1)[1]
        return section.split("', '", 1)[1].split("');", 1)[0]

    def test_same_transaction_lock_is_used_by_all_three_paths(self):
        self.assertEqual(self.migration.count("pg_catalog.pg_advisory_xact_lock("), 3)
        self.assertEqual(self.migration.count("pg_catalog.hashtextextended("), 3)
        self.assertEqual(
            self.migration.count(
                "v_lock_telegram_id::text || '':'' || v_lock_wallet_id::text || '':'' || v_lock_mint"
            ),
            3,
        )

    def test_confirmation_acquires_lock_before_order_row_lock(self):
        body = self._replacement_body("n:=pg_catalog.replace(d, '  select * into v_order")
        self.assertLess(
            body.index("pg_catalog.pg_advisory_xact_lock"),
            body.index("select * into v_order from sniper.live_orders where id = p_order_id for update"),
        )

    def test_fill_acquires_lock_before_order_row_lock(self):
        body = self._replacement_body("n:=pg_catalog.replace(d, '  SELECT * INTO v_order")
        self.assertLess(
            body.index("pg_catalog.pg_advisory_xact_lock"),
            body.index("SELECT * INTO v_order FROM sniper.live_orders WHERE id = p_order_id FOR UPDATE"),
        )

    def test_external_close_acquires_lock_before_order_row_lock(self):
        body = self._replacement_body("n:=pg_catalog.replace(d, '  SELECT * INTO v_order")
        self.assertLess(
            body.index("pg_catalog.pg_advisory_xact_lock"),
            body.index("SELECT * INTO v_order FROM sniper.live_orders WHERE id = p_order_id FOR UPDATE"),
        )
        self.assertIn("live_position_identity_changed_during_reconciliation", self.migration)


if __name__ == "__main__":
    unittest.main()
