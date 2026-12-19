from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
EXIT_MIGRATION = ROOT / "supabase" / "migrations" / "20261219200000_sniper_smart_money_shadow_exits.sql"
WORKER = ROOT / "sniper_discovery_feed.py"
SCORING_MIGRATION = ROOT / "supabase" / "migrations" / "20261219180000_sniper_smart_money_copy_shadow.sql"


class SmartMoneyShadowExitTests(unittest.TestCase):
    def test_exit_policy_is_virtual_and_isolated(self):
        sql = EXIT_MIGRATION.read_text(encoding="utf-8").lower()
        self.assertIn("stop_loss_pct numeric not null default 30", sql)
        self.assertIn("take_profit_pct numeric not null default 30", sql)
        self.assertIn("trailing_distance_pct numeric not null default 15", sql)
        self.assertIn("references public.sniper_smart_money_copy_signals(signature)", sql)
        self.assertIn("enable row level security", sql)
        self.assertNotIn("sniper.live_orders", sql)
        self.assertNotIn("sniper.positions", sql)

    def test_worker_uses_smart_money_signals_and_autonomous_exits(self):
        source = WORKER.read_text(encoding="utf-8")
        self.assertIn('sniper_smart_money_copy_signals', source)
        self.assertIn('sniper_smart_money_shadow_positions', source)
        self.assertIn('"stop_loss_pct": 30', source)
        self.assertIn('"take_profit_pct": 30', source)
        self.assertIn('"trailing_distance_pct": 15', source)
        self.assertIn("evaluate_shadow_exit(", source)
        self.assertIn('"exit_reason"', source)
        self.assertIn('reason = decision["exit_reason"]', source)
        self.assertIn('"live_execution": False', source)

    def test_shadow_prices_require_a_sol_quoted_pair(self):
        source = WORKER.read_text(encoding="utf-8")
        helper = source.split("def _best_sol_pair", 1)[1].split("async def _enrich_candidates", 1)[0]
        self.assertIn("WRAPPED_SOL", helper)
        self.assertIn('upper() == "SOL"', helper)
        self.assertIn("_best_sol_pair(rows, mint)", source)

    def test_wallet_qualification_is_recomputed_as_a_snapshot(self):
        sql = SCORING_MIGRATION.read_text(encoding="utf-8").lower()
        self.assertIn("set qualified=false", sql)
        self.assertLess(sql.index("set qualified=false"), sql.index("with per_mint as"))

    def test_observer_drains_existing_30_day_history_in_distinct_batches(self):
        sql = SCORING_MIGRATION.read_text(encoding="utf-8").lower()
        ingest = sql.split("insert into public.sniper_smart_money_trade_observations", 1)[1].split(
            "get diagnostics v_ingested", 1
        )[0]
        self.assertIn("received_at >= pg_catalog.now()-interval '30 days'", ingest)
        self.assertIn("not exists", ingest)
        self.assertIn("seen.signature=tt.signature", ingest)
        self.assertIn("limit 10000", ingest)
        self.assertIn("limit 250000", sql)

    def test_signal_freshness_matches_120_second_discovery_poll(self):
        sql = SCORING_MIGRATION.read_text(encoding="utf-8").lower()
        self.assertIn("interval '180 seconds'", sql)
        self.assertNotIn("interval '60 seconds'", sql)
        self.assertNotIn("interval '90 seconds'", sql)
        source = WORKER.read_text(encoding="utf-8")
        self.assertIn("timedelta(seconds=180)", source)
        self.assertRegex(source, r"total_seconds\(\)\s*>\s*180")

    def test_wallet_observation_is_not_limited_to_active_discovery_candidates(self):
        sql = SCORING_MIGRATION.read_text(encoding="utf-8").lower()
        ingest = sql.split("insert into public.sniper_smart_money_trade_observations", 1)[1].split(
            "get diagnostics v_ingested", 1
        )[0]
        self.assertIn("from sniper.token_trades tt", ingest)
        self.assertNotIn("join public.sniper_discovery_candidates", ingest)


if __name__ == "__main__":
    unittest.main()
