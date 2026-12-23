from pathlib import Path
import unittest


class FirstLaunchLockOrderMigrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[2]
        self.migration = (root / "supabase" / "migrations" /
            "20261223084510_first_launch_direct_event_lock_order.sql").read_text(
                encoding="utf-8"
            )

    def test_direct_and_batch_paths_use_the_same_table_lock_order(self):
        first_buy_insert = self.migration.index("INSERT INTO sniper.first_launch_buys")
        trade_upsert = self.migration.index("PERFORM public.sniper_trade_upsert")
        self.assertLess(first_buy_insert, trade_upsert)

    def test_first_buy_insert_remains_idempotent(self):
        self.assertIn(
            "ON CONFLICT ON CONSTRAINT first_launch_buys_pkey DO NOTHING",
            self.migration,
        )

    def test_live_order_and_position_logic_is_not_changed(self):
        self.assertNotIn("INSERT INTO sniper.live_orders", self.migration)
        self.assertNotIn("UPDATE sniper.positions", self.migration)


if __name__ == "__main__":
    unittest.main()
