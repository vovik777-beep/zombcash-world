from pathlib import Path
import unittest


class LiveExecutionRouteAttributionMigrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        self.sql = (root / "supabase" / "migrations" /
            "20261226040000_sniper_live_execution_route_attribution.sql").read_text(encoding="utf-8")

    def test_route_update_is_narrow_and_broadcasting_only(self):
        self.assertIn("AND side = 'buy'", self.sql)
        self.assertIn("AND status = 'broadcasting'", self.sql)
        self.assertIn("source_attribution ? 'candidate_feed'", self.sql)

    def test_only_actual_route_is_mutated(self):
        self.assertIn("jsonb_set(", self.sql)
        self.assertIn("'{execution_route}'", self.sql)
        self.assertNotIn("p_source_attribution", self.sql)
        self.assertNotIn("source_keys =", self.sql)
        self.assertNotIn("source_details =", self.sql)

    def test_route_allowlist_and_service_role_only(self):
        for route in ("jupiter", "pumpportal_fallback", "first_launch_pumpportal", "pumpportal"):
            self.assertIn("'" + route + "'", self.sql)
        self.assertIn("TO service_role", self.sql)
        self.assertIn("FROM PUBLIC, anon, authenticated", self.sql)


if __name__ == "__main__":
    unittest.main()
