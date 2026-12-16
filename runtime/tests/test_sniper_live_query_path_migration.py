from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase"
    / "migrations"
    / "20261216151000_optimize_sniper_live_query_paths.sql"
).read_text(encoding="utf-8")


class SniperLiveQueryPathMigrationTests(unittest.TestCase):
    def test_indexes_cover_slow_live_entry_exit_and_sell_reconciliation_paths(self):
        for name in (
            "token_trades_live_recent_buy_idx",
            "token_trades_live_first_buy_idx",
            "launches_creator_idx",
            "positions_user_mint_idx",
            "positions_open_mint_idx",
            "live_orders_sell_blocked_idx",
        ):
            self.assertIn(name, MIGRATION)

    def test_entry_candidates_prefilter_recent_buy_mints_before_lateral_lookup(self):
        self.assertIn("recent_buy_mints AS MATERIALIZED", MIGRATION)
        self.assertIn("candidate_mints AS MATERIALIZED", MIGRATION)
        self.assertIn("JOIN sniper.launches l", MIGRATION)
        self.assertIn("ORDER BY t.event_at ASC, t.id ASC", MIGRATION)
        self.assertIn("t.received_at - t.event_at <= interval '5 seconds'", MIGRATION)

    def test_live_arming_and_existing_order_position_guards_are_preserved(self):
        for required in (
            "s.mode = 'live'",
            "s.enabled = true",
            "s.live_armed = true",
            "s.live_confirmed_at IS NOT NULL",
            "w.custody_mode = 'managed'",
            "w.vault_secret_id IS NOT NULL",
            "s.max_open_positions",
            "s.creator_policy = 'first'",
            "s.creator_policy = 'repeat'",
            "o.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')",
        ):
            self.assertIn(required, MIGRATION)

    def test_function_contract_and_service_role_grant_are_preserved(self):
        for required in (
            "RETURNS TABLE(",
            "telegram_id bigint",
            "launch_at timestamp with time zone",
            "entry_at timestamp with time zone",
            "entry_price_sol numeric",
            "max_trade_sol numeric",
            "max_slippage_bps integer",
            "GRANT EXECUTE ON FUNCTION public.sniper_live_entry_candidates() TO service_role",
        ):
            self.assertIn(required, MIGRATION)


if __name__ == "__main__":
    unittest.main()
