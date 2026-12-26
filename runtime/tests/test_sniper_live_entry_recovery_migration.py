from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]
RUNTIME = Path(__file__).resolve().parents[1]
MIGRATION = (
    ROOT / "supabase" / "migrations"
    / "20261226050000_live_entry_candidates_recovery.sql"
).read_text(encoding="utf-8")
ENGINE = (RUNTIME / "sniper_live_engine.py").read_text(encoding="utf-8")
EXECUTION = (RUNTIME / "sniper_execution.py").read_text(encoding="utf-8")
LAUNCH_FEED = (RUNTIME / "sniper_launch_feed.py").read_text(encoding="utf-8")


class LiveEntryRecoveryMigrationTests(unittest.TestCase):
    def test_dex_early_filters_are_relaxed_without_removing_independent_buyers(self):
        self.assertIn("d.liquidity_usd >= 1500", MIGRATION)
        self.assertIn("d.volume_h1_usd >= 750", MIGRATION)
        self.assertIn("coalesce(d.buys_m5,0) >= 1", MIGRATION)
        self.assertIn("d.change_m5_pct BETWEEN 0.1 AND 20", MIGRATION)
        self.assertIn("f.buyers>=2", MIGRATION)
        self.assertIn("f.top_buy<=0.80*f.buy_sol", MIGRATION)

    def test_dexscreener_upstream_intake_matches_live_candidate_floor(self):
        self.assertIn("if liquidity < 1500:", LAUNCH_FEED)
        self.assertIn("if volume_h1 < 750:", LAUNCH_FEED)
        self.assertIn("if buys_m5 < 1:", LAUNCH_FEED)
        self.assertIn("max(1, sells_m5) * 1.25", LAUNCH_FEED)
        self.assertIn("max_move_pct=20.0", LAUNCH_FEED)
        self.assertIn("[:12] if capture.enabled else ranked[:12]", LAUNCH_FEED)

    def test_first_launch_window_accounts_for_queue_latency(self):
        self.assertIn("clock_timestamp()-interval ''35 seconds''", MIGRATION)
        self.assertIn("f.received_at BETWEEN now()-interval ''35 seconds''", MIGRATION)
        self.assertIn("f.event_at BETWEEN now()-interval ''12 seconds'' AND now()", MIGRATION)
        self.assertIn("LIVE_ENTRY_MAX_LATEST_TRADE_AGE_SECONDS = 15", ENGINE)
        self.assertIn("FIRST_LAUNCH_MAX_EVENT_AGE_SECONDS = 20", ENGINE)

    def test_boost_listing_freshness_uses_both_discovery_and_liquidity_times(self):
        self.assertIn("c.liquidity_observed_at, c.source_keys", MIGRATION)
        self.assertIn("least(c.last_seen_at, c.liquidity_observed_at)", MIGRATION)
        self.assertIn("THEN dcc.last_seen_at ELSE m.entry_at END", MIGRATION)
        self.assertIn("170 if is_boost_listing else", ENGINE)
        self.assertIn("candidate_expired_before_buy", ENGINE)

    def test_jupiter_cost_retry_is_prebroadcast_and_fails_closed(self):
        self.assertIn("Jupiter BUY cost preflight rejected first quote; refreshing once", EXECUTION)
        self.assertIn("await _guard_jupiter_buy_cost(", EXECUTION)
        self.assertIn("jupiter_buy_cost_over_cap", EXECUTION)
        self.assertIn("jupiter_dex_reverse_quote_unavailable", EXECUTION)


if __name__ == "__main__":
    unittest.main()
