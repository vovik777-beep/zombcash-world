from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "supabase"
    / "migrations"
    / "20261223090000_sniper_composite_trade_identity_and_verified_first_buy.sql"
)


class CompositeTradeIdentityMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_trade_identity_is_signature_mint_and_event_index(self):
        self.assertIn("ADD COLUMN IF NOT EXISTS event_index integer NOT NULL DEFAULT 0", self.sql)
        self.assertIn("DROP CONSTRAINT IF EXISTS token_trades_signature_key", self.sql)
        self.assertIn(
            "CREATE UNIQUE INDEX IF NOT EXISTS token_trades_event_identity_key",
            self.sql,
        )
        self.assertIn("ON sniper.token_trades(signature,mint,event_index)", self.sql)
        self.assertIn("ON CONFLICT (signature,mint,event_index) DO NOTHING", self.sql)
        self.assertIn("AND f.event_index=v_event_index", self.sql)
        self.assertNotIn("ON CONFLICT (signature) DO NOTHING", self.sql)

    def test_first_buy_claim_is_per_wallet_and_mint(self):
        self.assertIn("DROP CONSTRAINT IF EXISTS first_launch_buys_pkey", self.sql)
        self.assertIn("ON sniper.first_launch_buys(mint,trader)", self.sql)
        self.assertIn("ON CONFLICT(mint,trader) DO UPDATE SET", self.sql)
        self.assertIn("expired.trader=f.trader", self.sql)

    def test_first_buy_requires_order_and_complete_coverage(self):
        self.assertIn("ADD COLUMN IF NOT EXISTS order_verified boolean NOT NULL DEFAULT false", self.sql)
        self.assertIn("ADD COLUMN IF NOT EXISTS coverage_complete boolean NOT NULL DEFAULT false", self.sql)
        self.assertIn("AND f.order_verified IS TRUE AND f.coverage_complete IS TRUE", self.sql)
        self.assertIn("f.launch_slot", self.sql)
        self.assertIn("f.launch_transaction_index", self.sql)
        self.assertIn("(f.launch_slot,f.launch_transaction_index,f.launch_event_index)", self.sql)
        self.assertIn("(f.event_slot,f.transaction_index,f.event_index)", self.sql)

    def test_unverified_legacy_rows_fail_closed_by_default(self):
        self.assertIn("order_verified boolean NOT NULL DEFAULT false", self.sql)
        self.assertIn("coverage_complete boolean NOT NULL DEFAULT false", self.sql)


if __name__ == "__main__":
    unittest.main()
