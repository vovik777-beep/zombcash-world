from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase"
    / "migrations"
    / "20261216173530_sniper_early_entry_wash_resistant_confirmation.sql"
).read_text(encoding="utf-8")


class SniperEarlyEntryWashResistantTests(unittest.TestCase):
    def test_keeps_first_external_buy_as_the_anchor(self):
        self.assertIn("ORDER BY t.event_at ASC, t.id ASC", MIGRATION)
        self.assertIn("first_buy.first_buy_at >= pg_catalog.now() - interval '15 seconds'", MIGRATION)
        self.assertIn("first_buy.first_buy_sol >= 0.001", MIGRATION)

    def test_uses_a_short_confirmation_window(self):
        self.assertIn("first_buy.first_buy_at + interval '5 seconds'", MIGRATION)
        self.assertNotIn("s.buy_window_seconds", MIGRATION)

    def test_requires_independent_buyers_and_positive_flow(self):
        self.assertIn("stats.buy_count >= 2", MIGRATION)
        self.assertIn("stats.distinct_buyers >= 2", MIGRATION)
        self.assertIn("stats.buy_sol >= greatest(0.001, stats.sell_sol * 1.10)", MIGRATION)
        self.assertIn("stats.last_price >= first_buy.first_buy_price * 0.90", MIGRATION)
        self.assertIn("stats.last_price <= first_buy.first_buy_price * 1.12", MIGRATION)

    def test_rejects_single_wallet_trade_dominance(self):
        self.assertIn("stats.max_trader_trade_count <= ceil(stats.trade_count * 0.60)", MIGRATION)
        self.assertIn("GROUP BY trader_trade.trader", MIGRATION)

    def test_preserves_existing_live_safety_and_exposure_gates(self):
        self.assertIn("s.live_armed = true", MIGRATION)
        self.assertIn("s.live_confirmed_at IS NOT NULL", MIGRATION)
        self.assertIn("s.require_socials", MIGRATION)
        self.assertIn("s.max_open_positions", MIGRATION)
        self.assertIn("s.creator_policy = 'first'", MIGRATION)
        self.assertIn("s.creator_policy = 'repeat'", MIGRATION)
        self.assertIn("NOT EXISTS", MIGRATION)


if __name__ == "__main__":
    unittest.main()
