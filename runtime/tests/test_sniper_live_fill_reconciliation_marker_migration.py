from pathlib import Path
import unittest


class SniperLiveFillReconciliationMarkerMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261229050000_sniper_live_fill_reconciliation_marker.sql"
        ).read_text(encoding="utf-8")

    def test_fill_insert_marks_confirmed_order_reconciled(self):
        self.assertIn("CREATE OR REPLACE FUNCTION sniper.mark_live_order_fill_reconciled()", self.migration)
        self.assertIn("AFTER INSERT ON sniper.live_order_fills", self.migration)
        self.assertIn("EXECUTE FUNCTION sniper.mark_live_order_fill_reconciled()", self.migration)
        self.assertIn("AND status = 'confirmed'", self.migration)
        self.assertIn("fill_reconciled_at = coalesce(fill_reconciled_at, pg_catalog.now())", self.migration)

    def test_existing_confirmed_fill_rows_are_backfilled_idempotently(self):
        self.assertIn("UPDATE sniper.live_orders o", self.migration)
        self.assertIn("FROM sniper.live_order_fills f", self.migration)
        self.assertIn("AND o.status = 'confirmed'", self.migration)
        self.assertIn("AND o.fill_reconciled_at IS NULL", self.migration)
        self.assertIn("coalesce(o.fill_reconciled_at, f.created_at, pg_catalog.now())", self.migration)

    def test_migration_does_not_mutate_position_or_fill_amounts(self):
        self.assertNotIn("UPDATE sniper.positions", self.migration)
        self.assertNotIn("UPDATE sniper.live_order_fills", self.migration)
        self.assertNotIn("DELETE FROM", self.migration)


if __name__ == "__main__":
    unittest.main()
