from pathlib import Path
import unittest


class SniperLiveQuoteFillMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261221100000_sniper_live_stablecoin_quote_fills.sql"
        ).read_text(encoding="utf-8")

    def test_quote_metadata_is_persisted_with_strict_validation(self):
        self.assertIn("ADD COLUMN IF NOT EXISTS quote_mint text", self.migration)
        self.assertIn("ADD COLUMN IF NOT EXISTS quote_amount numeric", self.migration)
        self.assertIn("ADD COLUMN IF NOT EXISTS quote_decimals integer", self.migration)
        self.assertIn("p_quote_mint !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'", self.migration)
        self.assertIn("p_quote_amount IS NULL OR p_quote_amount <= 0", self.migration)
        self.assertIn("p_sol_amount <> 0", self.migration)

    def test_non_sol_fill_marks_position_unvalued_instead_of_reporting_false_loss(self):
        self.assertIn("ADD COLUMN IF NOT EXISTS quote_valuation_pending boolean NOT NULL DEFAULT false", self.migration)
        self.assertIn("SET quote_valuation_pending = true", self.migration)
        self.assertIn("gross_pnl_sol = NULL", self.migration)
        self.assertIn("net_pnl_sol = NULL", self.migration)
        self.assertIn("net_pnl_pct = NULL", self.migration)

    def test_dashboard_exposes_quote_proceeds_and_suppresses_false_wallet_cash_pnl(self):
        dashboard_migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261221110000_sniper_live_dashboard_quote_fill_metadata.sql"
        ).read_text(encoding="utf-8")
        self.assertIn("'quoteValuationPending', p.quote_valuation_pending", dashboard_migration)
        self.assertIn("'quoteMint', q.quote_mint", dashboard_migration)
        self.assertIn("'quoteAmount', q.quote_amount", dashboard_migration)
        self.assertIn("'quoteDecimals', q.quote_decimals", dashboard_migration)
        self.assertIn("'quoteSymbol', q.quote_symbol", dashboard_migration)
        self.assertIn("'quoteAssets', coalesce", dashboard_migration)
        self.assertIn("'mint', qa.quote_mint", dashboard_migration)
        self.assertIn("'amount', qa.quote_amount", dashboard_migration)
        self.assertIn("'decimals', qa.quote_decimals", dashboard_migration)
        self.assertIn("coalesce(nullif(ql.token_symbol, ''), 'UNKNOWN') AS quote_symbol", dashboard_migration)
        self.assertIn("quote_count=0", dashboard_migration)

    def test_future_position_updates_preserve_pending_valuation(self):
        self.assertIn("OLD.quote_valuation_pending IS TRUE AND NEW.quote_valuation_pending IS TRUE", self.migration)
        self.assertIn("CREATE TRIGGER sniper_positions_keep_quote_pnl_unvalued", self.migration)
        self.assertIn("BEFORE UPDATE ON sniper.positions", self.migration)


if __name__ == "__main__":
    unittest.main()