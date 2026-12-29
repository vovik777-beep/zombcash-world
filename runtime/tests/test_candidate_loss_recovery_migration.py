from pathlib import Path
import unittest


class CandidateLossRecoveryMigrationTests(unittest.TestCase):
    def test_dex_discovery_sources_join_the_live_dex_lane(self):
        migration = (
            Path(__file__).parents[1]
            / "supabase"
            / "migrations"
            / "20261229020000_recover_live_candidate_discovery_and_prelaunch_queue.sql"
        ).read_text(encoding="utf-8")
        self.assertIn("dexscreener_active", migration)
        self.assertIn("geckoterminal_new_pools", migration)
        self.assertIn("c.change_m5_pct BETWEEN 0.1 AND 100", migration)
        self.assertIn("LIMIT 50", migration)
        self.assertIn("last_observed_at", migration)
        self.assertIn("sniper.dex_signal_observations old", migration)
        self.assertIn("dex_selection_route_ownership", migration)
        self.assertIn("boost_gecko_source_overlap_anchor_missing", migration)
        self.assertIn("dex_latest_boost", migration)
        self.assertIn("execution_route IN (''boost_listing'',''jupiter'')", migration)

    def test_prelaunch_ranking_uses_measured_flow_without_widening_freshness(self):
        migration = (
            Path(__file__).parents[1]
            / "supabase"
            / "migrations"
            / "20261229020000_recover_live_candidate_discovery_and_prelaunch_queue.sql"
        ).read_text(encoding="utf-8")
        self.assertIn("independent_buy_sol_3s DESC", migration)
        self.assertIn("top_wallet_share ASC", migration)
        self.assertIn("15-second event freshness", migration)


if __name__ == "__main__":
    unittest.main()
from pathlib import Path
import unittest


class CandidateLossRecoveryMigrationTests(unittest.TestCase):
    def test_dex_discovery_sources_join_the_live_dex_lane(self):
        migration = (
            Path(__file__).parents[1]
            / "supabase"
            / "migrations"
            / "20261229020000_recover_live_candidate_discovery_and_prelaunch_queue.sql"
        ).read_text(encoding="utf-8")
        self.assertIn("dexscreener_active", migration)
        self.assertIn("geckoterminal_new_pools", migration)
        self.assertIn("c.change_m5_pct BETWEEN 0.1 AND 100", migration)
        self.assertIn("LIMIT 50", migration)
        self.assertIn("last_observed_at", migration)
        self.assertIn("sniper.dex_signal_observations old", migration)
        self.assertIn("dex_selection_route_ownership", migration)
        self.assertIn("boost_gecko_source_overlap_anchor_missing", migration)
        self.assertIn("dex_latest_boost", migration)
        self.assertIn("execution_route IN (''boost_listing'',''jupiter'')", migration)

    def test_prelaunch_ranking_uses_measured_flow_without_widening_freshness(self):
        migration = (
            Path(__file__).parents[1]
            / "supabase"
            / "migrations"
            / "20261229020000_recover_live_candidate_discovery_and_prelaunch_queue.sql"
        ).read_text(encoding="utf-8")
        self.assertIn("independent_buy_sol_3s DESC", migration)
        self.assertIn("top_wallet_share ASC", migration)
        self.assertIn("15-second event freshness", migration)


if __name__ == "__main__":
    unittest.main()
