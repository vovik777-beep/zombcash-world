from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "supabase" / "migrations" / "20261204150000_sniper_live_dashboard_token_metadata.sql"
ORDER_MIGRATION = ROOT / "supabase" / "migrations" / "20261204150500_sniper_live_order_token_metadata.sql"
EXIT_ORDER_MIGRATION = ROOT / "supabase" / "migrations" / "20261204151000_sniper_live_open_positions_latest_exit_order.sql"


class LiveDashboardTokenMetadataTests(unittest.TestCase):
    def test_positions_include_launch_symbol_and_name(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("coalesce(p.token_symbol,l.token_symbol)", sql)
        self.assertIn("coalesce(l.token_name,l.token_symbol)", sql)
        self.assertIn("where l.mint=p.mint", sql)

    def test_exit_monitor_uses_latest_sell_not_stale_position_pointer(self):
        sql = EXIT_ORDER_MIGRATION.read_text(encoding="utf-8")
        self.assertIn("o.side=''sell''", sql)
        self.assertIn("order by o.created_at desc limit 1", sql)
        self.assertIn("p.last_exit_order_id,", sql)


    def test_order_only_rows_include_launch_metadata(self):
        sql = ORDER_MIGRATION.read_text(encoding="utf-8")
        self.assertIn("coalesce(l.token_symbol", sql)
        self.assertIn("coalesce(l.token_name,l.token_symbol)", sql)
        self.assertIn("where l.mint=o.mint", sql)


if __name__ == "__main__":
    unittest.main()
