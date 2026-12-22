from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase"
    / "migrations"
    / "20261222150000_sniper_boost_listing_min_liquidity_100.sql"
).read_text(encoding="utf-8")


class BoostListingLiquidityMigrationTests(unittest.TestCase):
    def test_boost_listing_candidate_lane_requires_at_least_100_usd_liquidity(self):
        self.assertIn(
            "CREATE OR REPLACE FUNCTION public.sniper_live_boost_listing_entry_candidates()",
            MIGRATION,
        )
        source_candidates = MIGRATION.split(
            "WITH source_candidates AS MATERIALIZED (", 1
        )[1].split("\n)\nSELECT", 1)[0]
        self.assertIn("c.liquidity_usd >= 100", source_candidates)

    def test_existing_freshness_and_source_checks_are_preserved(self):
        self.assertIn("c.last_seen_at BETWEEN pg_catalog.now() - interval '180 seconds'", MIGRATION)
        self.assertIn("telegram:%", MIGRATION)
        self.assertIn("s.max_trade_sol <= opt.max_lot_sol", MIGRATION)
        self.assertIn("s.exclude_mayhem", MIGRATION)


if __name__ == "__main__":
    unittest.main()
