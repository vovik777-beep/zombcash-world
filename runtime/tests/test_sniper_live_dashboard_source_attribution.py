from pathlib import Path
import unittest


class LiveDashboardSourceAttributionMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261221152000_sniper_live_dashboard_source_attribution.sql"
        ).read_text(encoding="utf-8")

    def test_dashboard_is_patched_in_place_and_preserves_current_main_optimization(self):
        self.assertIn("pg_catalog.pg_get_functiondef", self.sql)
        self.assertIn("history_rows AS (", self.sql)
        self.assertIn("recent_history AS (", self.sql)
        self.assertIn("NOTIFY pgrst, 'reload schema'", self.sql)
        self.assertNotIn("WITH wallet AS (", self.sql)

    def test_positions_expose_persisted_attribution_and_route(self):
        self.assertIn("'sourceAttribution', COALESCE(p.source_attribution, '{}'::jsonb)", self.sql)
        self.assertIn("p.source_attribution ->> 'execution_route' = 'jupiter'", self.sql)
        self.assertIn("p.source_attribution ->> 'execution_route' = 'pump'", self.sql)
        self.assertIn("p.source_attribution ->> 'execution_route' = 'boost_listing'", self.sql)

    def test_orders_and_fills_expose_the_same_attribution_contract(self):
        self.assertGreaterEqual(
            self.sql.count("'sourceAttribution', COALESCE(q.source_attribution, '{}'::jsonb)"),
            2,
        )
        self.assertIn("p.source_attribution,", self.sql)

    def test_legacy_dex_label_is_preserved_without_guessing_other_sources(self):
        self.assertIn("WHEN dr.order_id IS NOT NULL THEN 'dex'", self.sql)
        self.assertIn("ELSE NULL END", self.sql)
        self.assertIn("COALESCE(p.source_attribution, '{}'::jsonb)", self.sql)

    def test_smart_money_is_not_added_as_a_strategy_route(self):
        self.assertNotIn("'smart_money'", self.sql.lower())
        self.assertNotIn("'smart-money'", self.sql.lower())


if __name__ == "__main__":
    unittest.main()
