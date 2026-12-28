from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "20261229002000_preserve_source_strategy_in_history_refresh.sql"


class PreserveSourceStrategyInHistoryRefreshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_explicit_strategy_precedes_route_fallbacks(self):
        strategy = self.sql.split("history_entry_strategy = CASE", 1)[1].split("history_dex_idle_exit_seconds", 1)[0]
        self.assertLess(strategy.index("source_attribution ->> 'strategy'"), strategy.index("execution_route' = 'jupiter'"))
        self.assertIn("THEN 'first_launch'", strategy)
        self.assertIn("THEN 'boost_listing'", strategy)

    def test_history_backfill_only_uses_explicit_strategy_or_exact_first_launch_identity(self):
        self.assertIn("UPDATE sniper.positions p", self.sql)
        self.assertIn("NULLIF(p.source_attribution ->> 'strategy', '') IS NOT NULL", self.sql)
        self.assertIn("candidate_feed' = 'sniper_first_launch_event_candidates'", self.sql)
        self.assertIn("execution_route' = 'first_launch_pumpportal'", self.sql)
        self.assertIn("history_entry_strategy IS DISTINCT FROM COALESCE", self.sql)

    def test_metadata_refresh_function_keeps_legacy_route_fallbacks(self):
        self.assertIn("execution_route' = 'pump'", self.sql)
        self.assertIn("execution_route' = 'jupiter'", self.sql)
        self.assertIn("sniper.dex_entry_orders", self.sql)


if __name__ == "__main__":
    unittest.main()
