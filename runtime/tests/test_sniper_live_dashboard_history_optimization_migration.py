from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "20261227110000_sniper_live_dashboard_snapshot_optimize_history.sql"


class LiveDashboardHistoryOptimizationMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_balance_history_window_is_bounded_before_running_balance_sort(self):
        self.assertIn("history_window_base AS", self.sql)
        self.assertIn("history_window_rows AS", self.sql)
        self.assertIn("greatest(b.baseline_at, v.start_at)", self.sql)
        self.assertIn("t.block_time > extract(epoch FROM greatest(b.baseline_at, v.start_at))", self.sql)
        self.assertIn("t.block_time <= extract(epoch FROM pg_catalog.now())", self.sql)
        self.assertIn("t.block_time <= extract(epoch FROM pg_catalog.now())", self.sql)
        history_ctes = self.sql.split("$history_ctes$", 1)[1].split("$history_ctes$", 1)[0]
        self.assertNotIn("history_rows AS (", history_ctes)

    def test_snapshot_fill_projection_keeps_only_order_ids_needed_by_ui(self):
        self.assertIn("jsonb_build_object('orderId', q.order_id)", self.sql)
        self.assertIn("FROM sniper.live_order_fills f", self.sql)
        self.assertIn("LIMIT 200", self.sql)

    def test_existing_closed_trade_history_and_current_position_contract_is_not_rewritten(self):
        self.assertIn("Closed positions are already served by the authenticated keyset-paginated History RPC", self.sql)
        self.assertIn("The snapshot remains focused on current positions and compact KPIs", self.sql)
        self.assertNotIn("CREATE OR REPLACE FUNCTION public.sniper_live_dashboard_history", self.sql)

    def test_no_trading_rules_or_order_mutations_are_changed(self):
        for forbidden in ("INSERT INTO sniper.live_orders", "UPDATE sniper.live_orders", "sniper_live_position_apply_fill"):
            self.assertNotIn(forbidden, self.sql)


if __name__ == "__main__":
    unittest.main()
