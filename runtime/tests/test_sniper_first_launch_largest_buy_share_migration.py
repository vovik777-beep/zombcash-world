from pathlib import Path
import unittest


class FirstLaunchLargestBuyShareMigrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        self.migration = (root / "supabase" / "migrations" /
            "20261223130000_first_launch_largest_buy_share.sql").read_text(
                encoding="utf-8"
            ).lower()

    def test_largest_signature_level_buy_is_limited_to_half_of_window_volume(self):
        self.assertIn("max(t.sol_amount)::numeric as signature_sol", self.migration)
        self.assertIn("group by t.signature", self.migration)
        self.assertIn("max(signature_sol) / sum(signature_sol)", self.migration)
        self.assertIn("concentration.max_buy_share <= 0.50", self.migration)

    def test_concentration_uses_the_existing_first_three_second_window(self):
        self.assertIn("first_trade.first_buy_at + interval '3 seconds'", self.migration)
        self.assertIn("concentration.priced_buy_count = trade_window.buy_count", self.migration)
        self.assertIn("trade_window.buy_count < 5", self.migration)

    def test_existing_first_launch_and_execution_safety_gates_remain(self):
        for fragment in (
            "sniper.first_buy_only_active()",
            "l.pool='pump'",
            "l.is_mayhem is not true",
            "s.enabled is true",
            "s.live_armed is true",
            "s.live_confirmed_at is not null",
            "w.status='active'",
            "w.custody_mode='managed'",
            "w.vault_secret_id is not null",
            "not exists (",
            "s.max_open_positions",
            "f.event_at between now()-interval '15 seconds' and now()",
        ):
            self.assertIn(fragment, self.migration)

    def test_no_buy_execution_or_sell_logic_is_modified(self):
        self.assertNotIn("insert into sniper.live_orders", self.migration)
        self.assertNotIn("update sniper.positions", self.migration)
        self.assertNotIn("sniper_live_exit_worker", self.migration)


if __name__ == "__main__":
    unittest.main()
