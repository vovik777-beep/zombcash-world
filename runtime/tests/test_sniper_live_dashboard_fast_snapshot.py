from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "20261229142000_sniper_live_dashboard_fast_snapshot_positions_only.sql"
API_SERVER = ROOT / "api_server.py"


class SniperLiveDashboardFastSnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")
        cls.api = API_SERVER.read_text(encoding="utf-8")

    def test_fast_rpc_is_limited_to_current_positions_and_order_attention(self):
        self.assertIn("public.sniper_live_dashboard_sniper_snapshot", self.sql)
        self.assertIn("'positions'", self.sql)
        self.assertIn("'orders'", self.sql)
        self.assertIn("'fills', '[]'::jsonb", self.sql)
        self.assertIn("o.status IN ('prepared','broadcasting','submitted','unknown')", self.sql)
        self.assertIn("o.status = 'confirmed'", self.sql)
        self.assertIn("NOT EXISTS (", self.sql)
        self.assertIn("LIMIT 100", self.sql)

    def test_fast_rpc_omits_stats_history_and_balance_history_work(self):
        for omitted in ("'closedStats'", "'balanceHistory'", "'quoteReceipts'", "history_window", "recent_history"):
            self.assertNotIn(omitted, self.sql)

    def test_fast_rpc_is_read_only_and_service_role_only(self):
        self.assertIn("SECURITY DEFINER", self.sql)
        self.assertIn("REVOKE ALL ON FUNCTION public.sniper_live_dashboard_sniper_snapshot(bigint) FROM PUBLIC, anon, authenticated", self.sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION public.sniper_live_dashboard_sniper_snapshot(bigint) TO service_role", self.sql)
        for forbidden in ("INSERT INTO sniper.live_orders", "UPDATE sniper.live_orders", "DELETE FROM sniper.positions"):
            self.assertNotIn(forbidden, self.sql)

    def test_api_uses_separate_short_cache_and_reuses_full_dashboard_kpis(self):
        self.assertIn("_SNIPER_DASHBOARD_SNIPER_CACHE_TTL_SECONDS = 8.0", self.api)
        self.assertIn('rpc/sniper_live_dashboard_sniper_snapshot', self.api)
        self.assertIn('stats_snapshot = await _sniper_dashboard_snapshot(key)', self.api)
        self.assertIn('poll_seconds = 3.0 if sniper_view else 15.0', self.api)
        self.assertIn('if view == "sniper"', self.api)


if __name__ == "__main__":
    unittest.main()
