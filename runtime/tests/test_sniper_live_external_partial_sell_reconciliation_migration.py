from pathlib import Path
import unittest


class SniperLiveExternalPartialSellReconciliationMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.migration = (
            Path(__file__).resolve().parents[2]
            / "supabase"
            / "migrations"
            / "20261231180000_sniper_live_external_partial_sell_reconciliation.sql"
        ).read_text(encoding="utf-8")

    def test_external_partial_fill_ledger_is_idempotent(self):
        self.assertIn("CREATE TABLE IF NOT EXISTS sniper.position_unlinked_external_sell_fills", self.migration)
        self.assertIn("UNIQUE (wallet_id, signature, mint)", self.migration)
        self.assertIn("position_unlinked_external_sell_fills_wallet_signature_mint_key", self.migration)

    def test_candidate_rpc_returns_only_open_positions_without_pending_sell_orders(self):
        self.assertIn("WHERE p.status = 'open'", self.migration)
        self.assertIn("pending.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')", self.migration)
        self.assertIn("pending.status = 'confirmed'", self.migration)
        self.assertIn("tt.side = 'sell'", self.migration)
        self.assertIn("o.signature = tt.signature", self.migration)
        self.assertIn("known_order_signatures", self.migration)
        self.assertIn("reconciled_signatures", self.migration)

    def test_apply_rpc_requires_exact_wallet_delta_and_chain_evidence(self):
        self.assertIn("p_expected_quantity - p_verified_wallet_balance IS DISTINCT FROM v_total_tokens", self.migration)
        self.assertIn("v_position.quantity IS DISTINCT FROM p_expected_quantity", self.migration)
        self.assertIn("pending_sell_order_exists", self.migration)
        self.assertIn("external_sell_signature_already_accounted", self.migration)
        self.assertIn("pg_catalog.pg_advisory_xact_lock", self.migration)

    def test_partial_fill_updates_remaining_quantity_without_closing_nonzero_assets(self):
        self.assertIn("quantity = p_verified_wallet_balance", self.migration)
        self.assertIn("invested_sol = v_remaining_invested", self.migration)
        self.assertIn("realized_proceeds_sol = v_realized_proceeds", self.migration)
        self.assertIn("status = CASE WHEN v_closed THEN 'closed' ELSE 'open' END", self.migration)
        self.assertIn("close_reason = CASE WHEN v_closed THEN 'external_sell_fill_reconciled' ELSE v_position.close_reason END", self.migration)
        self.assertNotIn("UPDATE sniper.live_orders", self.migration)
        self.assertNotIn("UPDATE sniper.user_settings", self.migration)

    def test_rpcs_are_service_role_only(self):
        self.assertIn("GRANT EXECUTE ON FUNCTION public.sniper_live_external_sell_balance_mismatch_candidates() TO service_role", self.migration)
        self.assertIn("GRANT EXECUTE ON FUNCTION public.sniper_live_position_apply_external_partial_sell_fills(uuid,numeric,numeric,jsonb) TO service_role", self.migration)
        self.assertIn("REVOKE ALL ON FUNCTION public.sniper_live_position_apply_external_partial_sell_fills", self.migration)


if __name__ == "__main__":
    unittest.main()
