from pathlib import Path
import unittest


class FirstLaunchEarliestMuxMigrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        self.migration = (root / "supabase" / "migrations" /
            "20261223090100_first_launch_earliest_mux_priority.sql").read_text(encoding="utf-8").lower()

    def test_mux_uses_ascending_first_buy_time_only_for_first_buy_mode(self):
        self.assertIn("sniper.first_buy_only_active()", self.migration)
        self.assertIn("then p.entry_at end asc, p.entry_at desc", self.migration)
        self.assertIn("expected pump ordering fragment not found", self.migration)


if __name__ == "__main__":
    unittest.main()
