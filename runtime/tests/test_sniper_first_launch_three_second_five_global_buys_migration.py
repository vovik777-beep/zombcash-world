from pathlib import Path
import unittest


class FirstLaunchThreeSecondFiveGlobalBuysMigrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        self.migration = (root / "supabase" / "migrations" /
            "20261223110000_first_launch_three_second_five_global_buys.sql").read_text(
                encoding="utf-8"
            ).lower()

    def test_three_second_window_is_anchored_to_first_token_buy(self):
        self.assertIn("min(t.event_at) as first_buy_at", self.migration)
        self.assertIn("clock_timestamp() >= first_trade.first_buy_at", self.migration)
        self.assertIn(
            "clock_timestamp() < first_trade.first_buy_at + interval '3 seconds'",
            self.migration,
        )

    def test_five_buy_limit_counts_unique_signatures_across_all_wallets(self):
        self.assertIn("count(distinct t.signature)::integer as buy_count", self.migration)
        self.assertIn("t.mint=f.mint", self.migration)
        self.assertIn("t.side='buy'", self.migration)
        self.assertIn("trade_window.buy_count < 5", self.migration)
        self.assertNotIn("t.trader =", self.migration)
        self.assertNotIn("telegram_id", self.migration.split("trade_window as (", 1)[-1].split(") where", 1)[0])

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
        self.assertNotIn("sniper_live_order_prepare", self.migration)
        self.assertNotIn("insert into sniper.live_orders", self.migration)
        self.assertNotIn("update sniper.positions", self.migration)


if __name__ == "__main__":
    unittest.main()
