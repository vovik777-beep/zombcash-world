from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "supabase" / "migrations" / "20261204150000_sniper_live_dashboard_token_metadata.sql"
ORDER_MIGRATION = ROOT / "supabase" / "migrations" / "20261204150500_sniper_live_order_token_metadata.sql"


class LiveDashboardTokenMetadataTests(unittest.TestCase):
    def test_positions_include_launch_symbol_and_name(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("'symbol',coalesce(p.token_symbol,l.token_symbol)", sql)
        self.assertIn("'name',coalesce(l.token_name,l.token_symbol)", sql)
        self.assertIn("where l.mint=p.mint", sql)

    def test_order_only_rows_include_launch_metadata(self):
        sql = ORDER_MIGRATION.read_text(encoding="utf-8")
        self.assertIn("'tokenSymbol',coalesce(l.token_symbol", sql)
        self.assertIn("'tokenName',coalesce(l.token_name,l.token_symbol)", sql)
        self.assertIn("where l.mint=o.mint", sql)


if __name__ == "__main__":
    unittest.main()
