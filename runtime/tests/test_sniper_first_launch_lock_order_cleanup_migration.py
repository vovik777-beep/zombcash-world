from pathlib import Path
import unittest


class FirstLaunchLockOrderCleanupMigrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[2]
        self.migration = (root / "supabase" / "migrations" /
            "20261223084708_first_launch_direct_event_lock_order_cleanup.sql").read_text(
                encoding="utf-8"
            )

    def test_direct_event_has_one_first_buy_insert_before_trade_upsert(self):
        self.assertEqual(self.migration.count("INSERT INTO sniper.first_launch_buys"), 1)
        self.assertLess(
            self.migration.index("INSERT INTO sniper.first_launch_buys"),
            self.migration.index("PERFORM public.sniper_trade_upsert"),
        )

    def test_insert_remains_idempotent_and_execution_logic_is_untouched(self):
        self.assertIn(
            "ON CONFLICT ON CONSTRAINT first_launch_buys_pkey DO NOTHING",
            self.migration,
        )
        self.assertNotIn("INSERT INTO sniper.live_orders", self.migration)
        self.assertNotIn("UPDATE sniper.positions", self.migration)


if __name__ == "__main__":
    unittest.main()
