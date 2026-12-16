from pathlib import Path
import unittest


class SniperQualifiedFirstBuyMigrationTests(unittest.TestCase):
    def setUp(self):
        self.migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261217010000_sniper_restore_qualified_first_buy_120s.sql"
        ).read_text(encoding="utf-8")

    def test_requires_first_external_buy_of_at_least_0005_sol(self):
        self.assertIn("t.sol_amount >= 0.005", self.migration)
        self.assertIn("t.sol_amount AS first_buy_sol", self.migration)
        self.assertIn("first_buy.first_buy_sol >= 0.005", self.migration)
        self.assertIn("t.trader IS DISTINCT FROM l.creator", self.migration)

    def test_uses_configured_window_capped_at_120_seconds(self):
        self.assertIn("s.buy_window_seconds", self.migration)
        self.assertIn("least(coalesce(s.buy_window_seconds, 60), 120)", self.migration)
        self.assertNotIn("interval '15 seconds'", self.migration)
        self.assertNotIn("interval '40 seconds'", self.migration)

    def test_does_not_wait_for_multiple_buys_or_distinct_buyers(self):
        self.assertNotIn("count(DISTINCT", self.migration)
        self.assertNotIn("min_buy_count", self.migration)
        self.assertNotIn("buy_count >=", self.migration)
        self.assertNotIn("price_move_pct", self.migration)

    def test_keeps_live_wallet_social_creator_duplicate_and_slot_guards(self):
        for required in (
            "s.live_armed = true",
            "w.custody_mode = 'managed'",
            "w.vault_secret_id IS NOT NULL",
            "NOT s.require_socials",
            "s.creator_policy = 'first'",
            "s.creator_policy = 'repeat'",
            "NOT EXISTS (",
            "p.status IN ('buy_pending', 'open', 'sell_pending')",
            "s.max_open_positions",
        ):
            self.assertIn(required, self.migration)


if __name__ == "__main__":
    unittest.main()
