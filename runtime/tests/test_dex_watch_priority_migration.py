from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "supabase"
    / "migrations"
    / "20261229145200_sniper_dex_watch_freshness_bucket.sql"
)


class DexWatchPriorityMigrationTests(unittest.TestCase):
    def test_existing_rpc_contract_and_limits_are_preserved(self):
        sql = MIGRATION.read_text(encoding="utf-8").lower()
        self.assertIn("returns table(mint text, source_key text)", sql)
        self.assertIn("limit 24", sql)
        self.assertIn("sniper.live_effective_open_limit", sql)
        self.assertIn("sniper.buy_has_ambiguous_failure", sql)
        self.assertIn("sniper.dex_cycle_can_prepare", sql)

    def test_market_priority_uses_freshness_demand_liquidity_and_volume(self):
        sql = MIGRATION.read_text(encoding="utf-8").lower()
        self.assertIn("order by", sql)
        self.assertIn("date_trunc('second', d.observed_at) desc", sql)
        self.assertIn("greatest(coalesce(d.buys_m5,0) - coalesce(d.sells_m5,0),0) desc", sql)
        self.assertIn("coalesce(d.buys_m5,0) desc", sql)
        self.assertIn("coalesce(d.liquidity_usd,0) desc", sql)
        self.assertIn("coalesce(d.volume_h1_usd,0) desc", sql)


if __name__ == "__main__":
    unittest.main()
