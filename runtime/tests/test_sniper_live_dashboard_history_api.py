from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
BASE_MIGRATION = ROOT / "supabase" / "migrations" / "20261223180000_sniper_live_dashboard_history_api.sql"
CASH_MIGRATION = ROOT / "supabase" / "migrations" / "20261224210000_sniper_position_cash_reconciliation_materialized.sql"
API_SERVER = ROOT / "api_server.py"
LAST_DAY_MIGRATION = ROOT / "supabase" / "migrations" / "20261226160000_sniper_live_dashboard_last_day_pnl.sql"


class LiveDashboardHistoryApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base_sql = BASE_MIGRATION.read_text(encoding="utf-8")
        cls.cash_sql = CASH_MIGRATION.read_text(encoding="utf-8")
        cls.api = API_SERVER.read_text(encoding="utf-8")
        cls.last_day_sql = LAST_DAY_MIGRATION.read_text(encoding="utf-8")

    def test_dashboard_snapshot_contains_only_active_and_parked_positions(self):
        self.assertIn("dashboard_positions_active_history_anchor_missing", self.base_sql)
        self.assertIn("AND p.status IN ('open', 'parked')", self.base_sql)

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
            self.assertIn(field, self.base_sql)
        self.assertIn("p.wallet_cash_reconciled IS TRUE", self.cash_sql)
        self.assertIn("sum(p.wallet_cash_net_sol)", self.cash_sql)
        self.assertIn("dashboard_cash_cte_anchor_missing", self.cash_sql)
        self.assertIn("dashboard_cash_references_remain", self.cash_sql)

    def test_snapshot_exposes_rolling_24_hour_pnl_and_invested_sol(self):
        self.assertIn("'lastDayPnlSol'", self.last_day_sql)
        self.assertIn("'lastDayInvestedSol'", self.last_day_sql)
        self.assertEqual(self.last_day_sql.count("interval '24 hours'"), 2)
        self.assertIn("dashboard_last_hour_stats_anchor_missing", self.last_day_sql)

    def test_history_rpc_is_bounded_and_keyset_paginated(self):
        self.assertIn("sniper_live_dashboard_history", self.cash_sql)
        self.assertIn("p_before_closed_at timestamptz DEFAULT NULL", self.cash_sql)
        self.assertIn("p_before_id text DEFAULT NULL", self.cash_sql)
        self.assertIn("LIMIT (LEAST(GREATEST(coalesce(p_limit, 30), 1), 100) + 1)", self.cash_sql)
        self.assertIn("p.id::text < p_before_id", self.cash_sql)
        self.assertIn("'hasMore'", self.cash_sql)
        self.assertIn("'nextCursor'", self.cash_sql)

    def test_history_is_a_read_only_projection_of_positions(self):
        history_sql = self.cash_sql.split("AS $history$", 1)[1].split("$history$;", 1)[0].lower()
        for forbidden in (
            "live_order_fills",
            "wallet_transactions",
            "live_orders_archive",
            "left join",
            "lateral",
            "group by",
            "sum(",
            "count(",
        ):
            self.assertNotIn(forbidden, history_sql)
        self.assertIn("from sniper.positions p", history_sql)
        self.assertIn("join wallet w on w.id = p.wallet_id", history_sql)
        self.assertIn("p.wallet_cash_net_sol", history_sql)
        self.assertIn("p.wallet_cash_pnl_pct", history_sql)
        self.assertIn("p.history_token_name", history_sql)
        self.assertIn("p.history_entry_strategy", history_sql)
        self.assertIn("p.history_dex_idle_exit_seconds", history_sql)
        self.assertIn("sniper_position_history_metadata_refresh", self.cash_sql)

    def test_cash_reconciliation_is_persisted_and_event_driven(self):
        for field in (
            "wallet_cash_fill_count",
            "wallet_cash_matched_count",
            "wallet_cash_buy_count",
            "wallet_cash_sell_count",
            "wallet_cash_quote_count",
            "wallet_cash_reconciled",
            "wallet_cash_buy_debit_sol",
            "wallet_cash_sell_credit_sol",
            "wallet_cash_net_sol",
            "wallet_cash_pnl_pct",
        ):
            self.assertIn(field, self.cash_sql)
        for trigger in (
            "sniper_position_cash_reconciliation_fill",
            "sniper_position_cash_reconciliation_live_order",
            "sniper_position_cash_reconciliation_archived_order",
            "sniper_position_cash_reconciliation_wallet_tx",
        ):
            self.assertIn(trigger, self.cash_sql)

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
            self.assertIn(field, self.cash_sql)

    def test_history_endpoint_is_authenticated_and_limits_page_size(self):
        self.assertIn("async def sniper_live_dashboard_history(request):", self.api)
        self.assertIn("_read_survivor_session(request)", self.api)
        self.assertIn("limit < 1 or limit > 100", self.api)
        self.assertIn('"rpc/sniper_live_dashboard_history"', self.api)
        self.assertIn('app.router.add_get("/api/sniper/live-dashboard/history", sniper_live_dashboard_history)', self.api)

    def test_strategy_aggregates_do_not_enable_smart_money(self):
        self.assertIn("smart.?money|wallet.?copy|profitable.?wallet", self.base_sql)
        self.assertNotIn("'SMART MONEY'", self.base_sql.upper())


if __name__ == "__main__":
    unittest.main()
