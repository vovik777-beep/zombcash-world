from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase"
    / "migrations"
    / "20261217120000_sniper_enforce_configured_entry_quality_and_total_daily_loss.sql"
).read_text(encoding="utf-8")


class SniperEntryQualityDailyLossGuardTests(unittest.TestCase):
    def test_uses_configured_minimum_buy_count(self):
        self.assertIn("stats.buy_count >= greatest(4, s.min_buy_count)", MIGRATION)
        self.assertIn("stats.trade_count BETWEEN greatest(4, s.min_buy_count) AND 8", MIGRATION)

    def test_requires_multiple_distinct_buyers(self):
        self.assertIn("count(DISTINCT t.trader) FILTER (WHERE t.side = 'buy' AND t.trader IS NOT NULL)", MIGRATION)
        self.assertIn("stats.distinct_buyers >= 3", MIGRATION)

    def test_daily_loss_guard_includes_open_and_parked_positions(self):
        self.assertIn("p.opened_at >= pg_catalog.date_trunc('day', pg_catalog.now())", MIGRATION)
        self.assertIn("p.closed_at >= pg_catalog.date_trunc('day', pg_catalog.now())", MIGRATION)
        self.assertNotIn("p.status = 'closed'", MIGRATION)

    def test_existing_social_creator_and_exposure_gates_remain(self):
        self.assertIn("s.require_socials", MIGRATION)
        self.assertIn("s.creator_policy = 'first'", MIGRATION)
        self.assertIn("s.max_open_positions", MIGRATION)
        self.assertIn("s.max_daily_loss_sol", MIGRATION)


if __name__ == "__main__":
    unittest.main()
