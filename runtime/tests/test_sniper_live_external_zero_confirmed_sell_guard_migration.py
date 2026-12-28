from pathlib import Path
import unittest


class SniperLiveConfirmedSellCloseGuardMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261228223000_sniper_live_external_zero_confirmed_sell_guard.sql"
        ).read_text(encoding="utf-8")

    def test_external_zero_close_waits_for_confirmed_unfilled_sell(self):
        self.assertIn("confirmed_sell.status = 'confirmed'", self.migration)
        self.assertIn("confirmed_sell.side = 'sell'", self.migration)
        self.assertIn("confirmed_sell.signature IS NOT NULL", self.migration)
        self.assertIn("confirmed_sell.id <> p_order_id", self.migration)
        self.assertIn("confirmed_sell_fill_pending", self.migration)
        self.assertIn("f.order_id = confirmed_sell.id", self.migration)

    def test_guard_is_scoped_to_same_wallet_mint_and_user(self):
        self.assertIn("confirmed_sell.telegram_id = v_position.telegram_id", self.migration)
        self.assertIn("confirmed_sell.wallet_id = v_position.wallet_id", self.migration)
        self.assertIn("confirmed_sell.mint = v_position.mint", self.migration)

    def test_existing_pending_order_guard_and_close_contract_are_preserved(self):
        self.assertIn("pending.status IN ('prepared','broadcasting','submitted','unknown')", self.migration)
        self.assertIn("v_position.last_exit_order_id IS DISTINCT FROM p_order_id", self.migration)
        self.assertIn("v_position.quantity IS DISTINCT FROM p_expected_quantity", self.migration)
        self.assertIn("close_reason = 'external_balance_zero_reconciled'", self.migration)
        self.assertIn("GRANT EXECUTE ON FUNCTION public.sniper_live_position_close_external_zero_balance", self.migration)


if __name__ == "__main__":
    unittest.main()
