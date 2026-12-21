import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API = (ROOT / "api_server.py").read_text(encoding="utf-8")
MIGRATION = (ROOT / "supabase/migrations/20261203180000_sniper_wallet_reconciliation_progress.sql").read_text(encoding="utf-8")
TREE = ast.parse(API)
FUNCTIONS = {
    node.name: node
    for node in ast.walk(TREE)
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
}


class SniperWalletReconciliationEndpointTests(unittest.TestCase):
    def test_scan_route_is_authenticated_and_archival_only(self):
        self.assertIn("sniper_wallet_reconciliation_scan", FUNCTIONS)
        source = ast.get_source_segment(API, FUNCTIONS["sniper_wallet_reconciliation_scan"])
        self.assertIn('request.headers.get("Origin", "") != ALLOWED_ORIGIN', source)
        self.assertIn("_read_survivor_session(request)", source)
        self.assertIn('os.getenv("SOLANA_ARCHIVAL_RPC_URL", "")', source)
        self.assertIn('os.getenv("HELIUS_RPC_URL", "")', source)
        self.assertIn("or os.getenv", source)
        self.assertIn('os.getenv("SOLANA_ARCHIVAL_RPC_HISTORY_GUARANTEED", "")', source)
        self.assertIn("or not archival_history_guaranteed", source)
        self.assertIn('"rpc/sniper_wallet_reconciliation_save_page"', source)
        self.assertIn('"rpc/sniper_wallet_reconciliation_finalize"', source)
        self.assertIn('"maxSupportedTransactionVersion": 0', source)
        self.assertIn('"p_target_balance_lamports": target_balance_lamports', source)
        self.assertIn('app.router.add_post("/api/sniper/wallet/reconciliation/scan", sniper_wallet_reconciliation_scan)', API)
        self.assertNotIn("sniper_live", source)
        self.assertNotIn("submitTransaction", source)

    def test_progress_sql_is_owner_scoped_atomic_and_idempotent(self):
        lower = " ".join(MIGRATION.lower().split())
        self.assertIn("primary key (wallet_id, signature)", lower)
        self.assertIn("for update", lower)
        self.assertIn("w.id = p_wallet_id and w.telegram_id = p_telegram_id", lower)
        self.assertIn("on conflict (wallet_id, signature) do nothing", lower)
        self.assertIn("scan_target_balance_lamports = p_target_balance_lamports", lower)
        self.assertIn("history_boundary_reached = history_boundary_reached or p_boundary_reached", lower)
        self.assertIn("v_state.scan_target_balance_lamports is distinct from p_observed_balance_lamports", lower)
        self.assertIn(
            "revoke all on function public.sniper_wallet_reconciliation_save_page(bigint, uuid, text, text, bigint, bigint, jsonb, boolean, bigint)",
            lower,
        )
        self.assertIn(
            "grant execute on function public.sniper_wallet_reconciliation_save_page(bigint, uuid, text, text, bigint, bigint, jsonb, boolean, bigint) to service_role",
            lower,
        )
        self.assertNotIn("grant execute on function public.sniper_wallet_reconciliation_save_page(bigint, uuid, text, text, bigint, jsonb", lower)

    def test_scan_page_is_bounded(self):
        source = ast.get_source_segment(API, FUNCTIONS["sniper_wallet_reconciliation_scan"])
        self.assertIn('"limit": 2', source)
        self.assertIn("retryable_statuses = {429, 500, 502, 503, 504}", source)
        self.assertIn("retryable_rpc_codes = {-32004, -32005, -32603}", source)
        self.assertIn("await asyncio.sleep(delay)", source)
        self.assertIn("Retry-After", source)
        self.assertIn("ClientTimeout(total=8, connect=3)", source)


    def test_wallet_balance_endpoint_includes_both_spl_token_programs(self):
        self.assertIn("sniper_wallet_balance", FUNCTIONS)
        source = ast.get_source_segment(API, FUNCTIONS["sniper_wallet_balance"])
        self.assertIn('request.headers.get("Origin", "") != ALLOWED_ORIGIN', source)
        self.assertIn("_read_survivor_session(request)", source)
        self.assertIn('"getTokenAccountsByOwner"', source)
        self.assertIn('"TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"', source)
        self.assertIn('"TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"', source)
        self.assertIn('"jsonParsed"', source)
        self.assertIn('"tokens": tokens', source)
        self.assertIn('"rawAmount": raw', source)
        self.assertIn('"commitment": "confirmed"', source)
        self.assertIn('"usdcBalance": usdc_balance', source)
        self.assertIn('"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"', source)
        self.assertIn('"decimals": usdc_token["decimals"] if usdc_token else 6', source)
        self.assertNotIn("secret", source.lower())


    def test_parked_position_sell_is_owner_scoped_confirmed_and_reconciled(self):
        self.assertIn("sniper_wallet_parked_sell", FUNCTIONS)
        source = ast.get_source_segment(API, FUNCTIONS["sniper_wallet_parked_sell"])
        self.assertIn('request.headers.get("Origin", "") != ALLOWED_ORIGIN', source)
        self.assertIn("_read_survivor_session(request)", source)
        self.assertIn('"SELL PARKED TOKEN"', source)
        self.assertIn('"rpc/sniper_live_parked_positions"', source)
        self.assertIn('latest_status in {"prepared","broadcasting","submitted","unknown"}', source)
        self.assertIn('latest_status=="confirmed" and not fill_exists', source)
        self.assertIn("get_wallet_token_balance", source)
        self.assertIn("simulate_pumpportal_sell", source)
        self.assertIn("_prepare_safe_live_sell_chunk", source)
        self.assertIn("range(1)", source)
        self.assertIn("client_order_id=request_id", source)
        self.assertIn("manual_probe=True", source)
        self.assertIn("submit_live_order", source)
        self.assertNotIn("await reconcile_unknown_live_orders", source)
        self.assertIn("_recover_stale_parked_signatureless_sell", source)
        self.assertLess(source.index("await _recover_stale_parked_signatureless_sell"), source.index('latest_status ='))
        self.assertIn("fetch_wallet_signatures_since", API)
        self.assertIn("expired_signatureless_parked_sell_no_chain_fill_balance_unchanged", API)
        self.assertIn("history_window_incomplete", API)
        self.assertIn('"remainingAmount"', source)
        self.assertIn('"broadcast":status in', source)
        self.assertIn('app.router.add_post("/api/sniper/wallet/parked-sell", sniper_wallet_parked_sell)', API)

    def test_parked_position_sell_migration_is_service_role_only(self):
        migration = (ROOT / "supabase/migrations/20261217090000_sniper_manual_sell_parked_wallet_assets.sql").read_text(encoding="utf-8").lower()
        self.assertIn("p.status='parked'", migration)
        self.assertIn("status in ('open','parked')", migration)
        self.assertIn("live_sell_already_pending", migration)
        self.assertIn("revoke all on function public.sniper_live_parked_positions(bigint) from public, anon, authenticated", migration)
        self.assertIn("grant execute on function public.sniper_live_parked_positions(bigint) to service_role", migration)
        self.assertIn("grant execute on function public.sniper_live_order_prepare(bigint,uuid,text,text,numeric,text) to service_role", migration)


if __name__ == "__main__":
    unittest.main()
