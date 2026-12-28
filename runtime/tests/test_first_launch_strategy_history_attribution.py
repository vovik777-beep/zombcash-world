from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "20261229001000_first_launch_strategy_history_attribution.sql"
ENGINE = (ROOT / "sniper_live_engine.py").read_text(encoding="utf-8")


class FirstLaunchStrategyHistoryAttributionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_only_exact_first_launch_feed_and_route_are_mapped(self):
        self.assertIn("candidate_feed' = 'sniper_first_launch_event_candidates'", self.sql)
        self.assertIn("execution_route' = 'first_launch_pumpportal'", self.sql)
        self.assertIn("jsonb_build_object('strategy', 'first_launch')", self.sql)

    def test_trigger_copies_order_strategy_then_uses_explicit_first_launch_mapping(self):
        self.assertIn("SELECT COALESCE(o.source_attribution, '{}'::jsonb)", self.sql)
        self.assertIn("NEW.source_attribution ->> 'candidate_feed' = 'sniper_first_launch_event_candidates'", self.sql)
        self.assertIn("NEW.source_attribution ->> 'execution_route' = 'first_launch_pumpportal'", self.sql)
        self.assertIn("NEW.history_entry_strategy := NULLIF(NEW.source_attribution ->> 'strategy', '')", self.sql)

    def test_existing_order_and_position_rows_are_backfilled_only_when_strategy_missing(self):
        self.assertIn("UPDATE sniper.live_orders o", self.sql)
        self.assertIn("UPDATE sniper.positions p", self.sql)
        self.assertEqual(self.sql.count("NULLIF(p.source_attribution ->> 'strategy', '') IS NULL"), 1)
        self.assertIn("WHERE p.history_entry_strategy IS NULL", self.sql)

    def test_runtime_tags_first_launch_order_explicitly(self):
        start = ENGINE.index("source_attribution={", ENGINE.index("async def process_live_entry_candidates"))
        end = ENGINE.index("},\n                **route_kwargs", start)
        attribution = ENGINE[start:end]
        self.assertIn('{"strategy": "first_launch"}', attribution)
        self.assertIn('"sniper_first_launch_event_candidates"', attribution)


if __name__ == "__main__":
    unittest.main()
