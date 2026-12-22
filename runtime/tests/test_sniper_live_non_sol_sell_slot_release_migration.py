from pathlib import Path
import unittest


class NonSolSellSlotReleaseMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.migration = (
            Path(__file__).resolve().parents[1]
            / "supabase" / "migrations"
            / "20261222153000_sniper_live_non_sol_sell_slot_release.sql"
        ).read_text(encoding="utf-8").lower()

    def test_zero_sol_proceeds_are_allowed_only_for_sell(self):
        self.assertIn("p_sol_amount is null or p_sol_amount < 0", self.migration)
        self.assertIn("if p_sol_amount = 0 and exists", self.migration)
        self.assertIn("o.side <> 'sell'", self.migration)
        self.assertIn("zero_sol_proceeds_sell_only", self.migration)

    def test_full_confirmed_non_sol_sell_releases_open_position(self):
        self.assertIn("v_closed := v_remaining_quantity = 0", self.migration)
        self.assertIn("status = case when v_closed then 'closed' else 'open' end", self.migration)
        self.assertIn("closed_at = case when v_closed then v_block_time else null end", self.migration)

    def test_duplicate_fill_and_order_confirmation_guards_remain(self):
        self.assertIn("v_order.status <> 'confirmed'", self.migration)
        self.assertIn("if found then", self.migration)
        self.assertIn("'duplicate',true", self.migration)

    def test_partial_sell_keeps_remaining_quantity_open(self):
        self.assertIn("v_remaining_quantity := v_position.quantity - p_token_amount", self.migration)
        self.assertIn("status = case when v_closed then 'closed' else 'open' end", self.migration)


if __name__ == "__main__":
    unittest.main()
