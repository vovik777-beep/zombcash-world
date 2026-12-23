from pathlib import Path
import unittest


class FirstLaunchCrossSourceMigrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[2]
        self.migration = (root / "supabase" / "migrations" /
            "20261223084233_first_launch_cross_source_candidates.sql").read_text(
                encoding="utf-8"
            ).lower()

    def test_launch_provider_is_not_required_to_match_trade_provider(self):
        self.assertIn("p_source text", self.migration)
        self.assertNotIn("l.source=p_source", self.migration)
        self.assertIn("v_launch.source", self.migration)
        self.assertIn("jsonb_build_object('source',p_source)", self.migration)

    def test_launch_source_switches_are_applied_independently(self):
        self.assertIn("new_launches,sources,pumpdev", self.migration)
        self.assertIn("new_launches,sources,pumpportal_launches", self.migration)
        self.assertIn("when 'shrine' then true", self.migration)
        self.assertIn("new_launches,enabled", self.migration)

    def test_first_launch_time_and_global_buy_gates_are_unchanged(self):
        for fragment in (
            "interval '5 seconds'",
            "trade_window.buy_count < 5",
            "f.event_at between now()-interval '15 seconds' and now()",
            "l.is_mayhem is not true",
            "w.status='active'",
            "w.custody_mode='managed'",
            "w.vault_secret_id is not null",
            "s.max_open_positions",
        ):
            self.assertIn(fragment, self.migration)

    def test_no_order_or_position_execution_logic_is_added(self):
        self.assertNotIn("insert into sniper.live_orders", self.migration)
        self.assertNotIn("update sniper.positions", self.migration)


if __name__ == "__main__":
    unittest.main()
