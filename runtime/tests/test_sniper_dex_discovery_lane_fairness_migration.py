from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "supabase"
    / "migrations"
    / "20261230073000_sniper_dex_discovery_lane_fairness.sql"
)


class DexDiscoveryLaneFairnessMigrationTests(unittest.TestCase):
    def test_candidate_rpc_reserves_capacity_for_each_source_lane(self):
        sql = MIGRATION.read_text(encoding="utf-8").lower()
        self.assertIn("partition by b.source_lane", sql)
        self.assertIn("source_lane='trending_5m' and lane_rank<=25", sql)
        self.assertIn("source_lane='flow_only' and lane_rank<=15", sql)
        self.assertIn("source_lane='legacy' and lane_rank<=10", sql)
        self.assertIn("limit 50", sql)

    def test_source_controls_and_existing_market_safety_are_preserved(self):
        sql = MIGRATION.read_text(encoding="utf-8").lower()
        self.assertIn("cfg.discovery_sources #>> '{dex_selection,enabled}'='true'", sql)
        self.assertIn("dexscreener_profiles_flow", sql)
        self.assertIn("c.pair_address ~", sql)
        self.assertIn("c.dex_id in", sql)
        self.assertIn("c.quote_mint in", sql)
        self.assertIn("c.liquidity_usd>=1500", sql)
        self.assertIn("c.volume_h1_usd>=750", sql)


if __name__ == "__main__":
    unittest.main()
