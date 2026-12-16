from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase"
    / "migrations"
    / "20261216180000_sniper_immediate_first_external_buy.sql"
).read_text(encoding="utf-8")


class SniperImmediateFirstBuyTests(unittest.TestCase):
    def test_enters_on_first_external_buy_without_waiting_for_more_trades(self):
        self.assertIn("ORDER BY t.event_at ASC, t.id ASC", MIGRATION)
        self.assertIn("LIMIT 1", MIGRATION)
        self.assertIn("first_buy.first_buy_at >= pg_catalog.now() - interval '15 seconds'", MIGRATION)
        self.assertIn("first_buy.first_buy_sol >= 0.001", MIGRATION)
        self.assertNotIn("distinct_buyers", MIGRATION)
        self.assertNotIn("max_trader_trade_count", MIGRATION)
        self.assertNotIn("interval '5 seconds'\n  ) stats", MIGRATION)

    def test_preserves_wallet_and_live_execution_safety(self):
        self.assertIn("s.live_armed = true", MIGRATION)
        self.assertIn("s.live_confirmed_at IS NOT NULL", MIGRATION)
        self.assertIn("w.custody_mode = 'managed'", MIGRATION)
        self.assertIn("w.vault_secret_id IS NOT NULL", MIGRATION)
        self.assertIn("NOT EXISTS", MIGRATION)
        self.assertIn("s.max_open_positions", MIGRATION)

    def test_creator_and_user_selected_social_rules_remain(self):
        self.assertIn("t.trader IS DISTINCT FROM l.creator", MIGRATION)
        self.assertIn("s.require_socials", MIGRATION)
        self.assertIn("s.creator_policy = 'first'", MIGRATION)
        self.assertIn("s.creator_policy = 'repeat'", MIGRATION)


if __name__ == "__main__":
    unittest.main()
