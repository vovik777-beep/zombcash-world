from pathlib import Path
import unittest


class RepeatBuyProfitabilityMigrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[2]
        self.migration = (root / "supabase" / "migrations" /
            "20261223085154_repeat_buy_requires_profitable_previous_position.sql").read_text(
                encoding="utf-8"
            )

    def test_latest_closed_position_must_be_strictly_profitable(self):
        self.assertIn("coalesce(p.net_pnl_sol,0) <= 0", self.migration)
        self.assertIn("newer.status='closed'", self.migration)
        self.assertIn("newer.id", self.migration)
        self.assertIn("p.id", self.migration)

    def test_every_reentry_candidate_lane_uses_the_shared_guard(self):
        self.assertIn("sniper_live_boost_listing_entry_candidates", self.migration)
        self.assertIn("sniper_live_dex_entry_candidates", self.migration)
        self.assertIn("sniper_live_smart_money_entry_candidates", self.migration)
        self.assertGreaterEqual(
            self.migration.count("public.sniper_repeat_buy_allowed("), 4
        )

    def test_generic_buy_prepare_is_the_final_repeat_buy_gate(self):
        self.assertIn("repeat_buy_not_allowed_after_loss_or_unknown", self.migration)
        self.assertIn("live_buy_already_pending_or_unreconciled", self.migration)
        self.assertIn("'prepared','broadcasting','submitted','unknown'", self.migration)
        self.assertIn("'buy_pending','open','sell_pending','parked'", self.migration)

    def test_buy_guard_does_not_change_sell_execution(self):
        self.assertNotIn("RAISE EXCEPTION 'repeat_buy_not_allowed_after_loss_or_unknown';\n   ELSE", self.migration)
        self.assertNotIn("UPDATE sniper.positions", self.migration)
        self.assertNotIn("DELETE FROM sniper.positions", self.migration)


if __name__ == "__main__":
    unittest.main()
