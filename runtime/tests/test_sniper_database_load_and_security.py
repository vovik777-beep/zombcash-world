from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase"
    / "migrations"
    / "20261220220000_sniper_database_load_and_security_hardening.sql"
).read_text(encoding="utf-8")


class SniperDatabaseLoadAndSecurityTests(unittest.TestCase):
    def test_dashboard_and_discovery_covering_indexes_are_present(self):
        self.assertIn("wallet_transactions_dashboard_history_cover_idx", MIGRATION)
        self.assertIn("(wallet_id, telegram_id, block_time DESC, (coalesce(signature, '')) DESC)", MIGRATION)
        self.assertIn("token_trades_mint_event_trader_cover_idx", MIGRATION)
        self.assertIn("(mint, event_at DESC, trader)", MIGRATION)
        self.assertIn("INCLUDE (side, sol_amount)", MIGRATION)

    def test_dashboard_history_window_is_bounded_and_timestamp_predicate_is_indexable(self):
        self.assertIn("recent_history_rows AS", MIGRATION)
        self.assertIn("history_prior AS", MIGRATION)
        self.assertIn("ORDER BY t.block_time DESC, coalesce(t.signature, '') DESC", MIGRATION)
        self.assertIn("Dashboard history source pattern changed", MIGRATION)
        self.assertIn("FROM recent_history_rows r", MIGRATION)
        self.assertIn("t.block_time > extract(epoch FROM b.baseline_at)", MIGRATION)
        self.assertIn("wallet_transactions_wallet_signature_confirmed_idx", MIGRATION)
        self.assertIn("live_order_fills_position_wallet_cover_idx", MIGRATION)
        self.assertIn("refusing partial optimization", MIGRATION)

    def test_discovery_aggregate_is_removed_from_ingest_hot_path(self):
        self.assertIn("sniper_discovery_ingest_batch(p_rows jsonb)", MIGRATION)
        self.assertIn("sniper_discovery_upsert_batch(p_rows)", MIGRATION)
        self.assertIn("cron.schedule(", MIGRATION)
        self.assertIn("'* * * * *'", MIGRATION)
        self.assertIn("last_metrics_refresh_at=excluded.last_metrics_refresh_at", MIGRATION)
        self.assertIn("Discovery refresh watermark insertion point changed", MIGRATION)
        self.assertIn("sniper_discovery_refresh_metrics()", MIGRATION)
        ingest = MIGRATION.split("CREATE OR REPLACE FUNCTION public.sniper_discovery_ingest_batch", 1)[1]
        ingest = ingest.split("$function$;", 1)[0]
        self.assertNotIn("sniper_discovery_refresh_metrics()", ingest)

    def test_discovery_metrics_reuse_a_single_materialized_trade_scan(self):
        self.assertIn("candidate_trades as materialized", MIGRATION)
        self.assertIn("from candidate_trades t", MIGRATION)
        self.assertIn("t.trader IS NOT NULL AND t.trader <> ''", MIGRATION)
        self.assertIn("Discovery trade aggregation pattern changed", MIGRATION)
        self.assertIn("sniper_discovery_refresh_metrics()", MIGRATION)

    def test_burn_trigger_functions_are_not_security_definer_public_rpcs(self):
        for name in (
            "sniper_block_orders_during_parked_burn",
            "sniper_block_withdrawals_during_parked_burn",
        ):
            self.assertIn(f"ALTER FUNCTION public.{name}() SECURITY INVOKER", MIGRATION)
            self.assertIn(f"REVOKE ALL ON FUNCTION public.{name}() FROM PUBLIC, anon, authenticated", MIGRATION)
            self.assertIn(f"GRANT EXECUTE ON FUNCTION public.{name}() TO service_role", MIGRATION)

    def test_launch_prune_remains_available_to_service_role_only(self):
        self.assertIn(
            "REVOKE ALL ON FUNCTION public.sniper_launch_prune(integer) FROM PUBLIC, anon, authenticated",
            MIGRATION,
        )
        self.assertIn(
            "GRANT EXECUTE ON FUNCTION public.sniper_launch_prune(integer) TO service_role",
            MIGRATION,
        )


if __name__ == "__main__":
    unittest.main()
