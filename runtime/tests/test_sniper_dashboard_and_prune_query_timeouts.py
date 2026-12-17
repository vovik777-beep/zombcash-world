from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = (
    ROOT / "supabase" / "migrations"
    / "20261217190000_sniper_dashboard_and_prune_query_timeouts.sql"
).read_text(encoding="utf-8")


class SniperDashboardAndPruneQueryTimeoutTests(unittest.TestCase):
    def test_dashboard_returns_bounded_recent_orders_fills_and_history(self):
        self.assertIn("LIMIT 300", MIGRATION)
        self.assertIn("LIMIT 500", MIGRATION)
        self.assertIn("'positions'", MIGRATION)
        self.assertIn("'orders'", MIGRATION)
        self.assertIn("'fills'", MIGRATION)
        self.assertIn("'balanceHistory'", MIGRATION)

    def test_dashboard_history_calculates_balance_before_display_limit(self):
        history = MIGRATION.split("history_balances AS (", 1)[1]
        self.assertIn("sum(delta_lamports) OVER", history)
        self.assertIn("FROM history_balances", MIGRATION)
        self.assertIn("LIMIT 500", MIGRATION)

    def test_dashboard_supporting_indexes_cover_user_wallet_and_time_lookups(self):
        self.assertIn("sniper_wallet_transactions_user_wallet_time_idx", MIGRATION)
        self.assertIn("sniper_live_orders_dashboard_idx", MIGRATION)
        self.assertIn("sniper_live_order_fills_dashboard_idx", MIGRATION)
        self.assertIn("sniper_token_trades_mint_received_idx", MIGRATION)

    def test_trade_prune_does_not_skip_first_100k_rows_with_offset(self):
        prune = MIGRATION.split(
            "CREATE OR REPLACE FUNCTION public.sniper_trade_prune", 1
        )[1]
        self.assertNotIn("OFFSET 100000", prune)
        self.assertIn("SELECT count(*) INTO v_trade_count", prune)
        self.assertIn("ORDER BY received_at ASC", prune)
        self.assertIn("LIMIT least(v_batch_size", prune)


if __name__ == "__main__":
    unittest.main()
