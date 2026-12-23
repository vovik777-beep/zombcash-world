from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "20261223170000_sniper_live_dashboard_history_api.sql"
API_SERVER = ROOT / "api_server.py"


class LiveDashboardHistoryApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")
        cls.api = API_SERVER.read_text(encoding="utf-8")

    def test_dashboard_snapshot_contains_only_active_and_parked_positions(self):
        self.assertIn("dashboard_positions_active_history_anchor_missing", self.sql)
        self.assertIn("AND p.status IN ('open', 'parked')", self.sql)
        self.assertNotIn("AND (p.status IN ('open', 'parked') OR p.opened_at", self.sql)

    def test_snapshot_exposes_compact_closed_trade_statistics(self):
        for field in (
            "'closedStats'",
            "'closedCount'",
            "'valuedCount'",
            "'profitableCount'",
            "'losingCount'",
            "'realizedPnlSol'",
            "'closedInvestedSol'",
            "'lastHourPnlSol'",
            "'cashReconciledCount'",
            "'cashPnlSol'",
            "'strategyCounts'",
            "'unattributedCount'",
        ):
            self.assertIn(field, self.sql)

    def test_history_rpc_is_bounded_and_keyset_paginated(self):
        self.assertIn("sniper_live_dashboard_history", self.sql)
        self.assertIn("p_before_closed_at timestamptz DEFAULT NULL", self.sql)
        self.assertIn("p_before_id text DEFAULT NULL", self.sql)
        self.assertIn("LIMIT (LEAST(GREATEST(coalesce(p_limit, 30), 1), 100) + 1)", self.sql)
        self.assertIn("p.id::text < p_before_id", self.sql)
        self.assertIn("'hasMore'", self.sql)
        self.assertIn("'nextCursor'", self.sql)

    def test_history_keeps_economic_cash_and_source_attribution_fields(self):
        for field in (
            "'sourceAttribution'",
            "'entryStrategy'",
            "'netPnlSol'",
            "'walletCashReconciled'",
            "'walletBuyDebitSol'",
            "'walletSellCreditSol'",
            "'walletPnlSol'",
            "'quoteValuationPending'",
        ):
            self.assertIn(field, self.sql)

    def test_history_endpoint_is_authenticated_and_limits_page_size(self):
        self.assertIn("async def sniper_live_dashboard_history(request):", self.api)
        self.assertIn("_read_survivor_session(request)", self.api)
        self.assertIn("limit < 1 or limit > 100", self.api)
        self.assertIn('"rpc/sniper_live_dashboard_history"', self.api)
        self.assertIn('app.router.add_get("/api/sniper/live-dashboard/history", sniper_live_dashboard_history)', self.api)

    def test_strategy_aggregates_do_not_enable_smart_money(self):
        self.assertIn("smart.?money|wallet.?copy|profitable.?wallet", self.sql)
        self.assertNotIn("'SMART MONEY'", self.sql.upper())


if __name__ == "__main__":
    unittest.main()
