from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).parents[1]
    / "supabase"
    / "migrations"
    / "20261229020000_recover_live_candidate_discovery_and_prelaunch_queue.sql"
).read_text(encoding="utf-8")


class CandidateLossRecoveryMigrationTests(unittest.TestCase):
    def test_existing_dex_discovery_lane_uses_provider_presence_and_bounded_intake(self):
        self.assertIn("sniper.dex_discovery_market_candidates()", MIGRATION)
        self.assertIn("last_observed_at", MIGRATION)
        self.assertIn("c.change_m5_pct BETWEEN 0.1 AND 100", MIGRATION)
        self.assertIn("LIMIT 50", MIGRATION)
        self.assertIn("180 seconds", MIGRATION)

    def test_dex_discovery_is_not_captured_by_telegram_only_boost_lane(self):
        self.assertIn("sniper.mux_boost_candidates(bigint[])", MIGRATION)
        self.assertIn("boost_listing_dex_ownership", MIGRATION)
        self.assertIn("dexscreener_active", MIGRATION)
        self.assertIn("geckoterminal_new_pools", MIGRATION)
        self.assertIn("dex_latest_boost", MIGRATION)
        self.assertIn("boost_gecko_source_overlap_anchor_missing", MIGRATION)

    def test_mux_keeps_late_provider_provenance_for_jupiter(self):
        self.assertIn("source_message_at'', ''last_observed_at", MIGRATION)
        self.assertIn("execution_route IN (''boost_listing'',''jupiter'')", MIGRATION)

    def test_prelaunch_ranking_and_freshness_are_preserved_not_rewritten(self):
        self.assertIn("independent_buyers_5s DESC", MIGRATION)
        self.assertIn("independent_buy_sol_3s DESC", MIGRATION)
        self.assertIn("top_wallet_share ASC", MIGRATION)
        self.assertIn("interval ''15 seconds''", MIGRATION)
        self.assertIn("completion-driven", MIGRATION)


if __name__ == "__main__":
    unittest.main()
