from pathlib import Path
import unittest


class SniperLiveExternalSellFillReconciliationMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261229060000_sniper_live_external_sell_fill_reconciliation.sql"
        ).read_text(encoding="utf-8")

    def test_external_fill_ledger_is_idempotent_per_wallet_signature_and_mint(self):
        self.assertIn("CREATE TABLE IF NOT EXISTS sniper.position_external_sell_fills", self.migration)
        self.assertIn("UNIQUE (wallet_id, signature, mint)", self.migration)
        self.assertIn("position_external_sell_fills existing", self.migration)

    def test_candidate_selector_only_targets_open_full_position_failed_sells(self):
        self.assertIn("WHERE p.status = 'open'", self.migration)
        self.assertIn("o.status = 'failed'", self.migration)
        self.assertIn("o.error_code = 'confirmed_sell_chain_failure'", self.migration)
        self.assertIn("o.amount = p.quantity", self.migration)
        self.assertIn("event.token_amount = p.quantity", self.migration)
        self.assertIn("event.event_at >= failed.created_at", self.migration)
        self.assertNotIn("p.status IN ('open','parked')", self.migration)

    def test_apply_rpc_revalidates_identity_and_excludes_parked_positions(self):
        self.assertIn("v_position.status <> 'open'", self.migration)
        self.assertIn("v_position.quantity IS DISTINCT FROM p_expected_quantity", self.migration)
        self.assertIn("p_token_amount IS DISTINCT FROM p_expected_quantity", self.migration)
        self.assertIn("pending_order_exists", self.migration)
        self.assertIn("trade_feed_evidence_mismatch", self.migration)
        self.assertIn("pg_catalog.pg_advisory_xact_lock", self.migration)

    def test_apply_rpc_updates_only_position_accounting_and_external_fill_ledger(self):
        self.assertIn("INSERT INTO sniper.position_external_sell_fills", self.migration)
        self.assertIn("realized_proceeds_sol = v_realized_proceeds", self.migration)
        self.assertIn("total_fees_sol = v_total_fees", self.migration)
        self.assertIn("close_reason = 'external_sell_fill_reconciled'", self.migration)
        self.assertNotIn("UPDATE sniper.user_settings", self.migration)
        self.assertNotIn("UPDATE sniper.live_orders", self.migration)
        self.assertNotIn("UPDATE sniper.positions p SET status = 'parked'", self.migration)


if __name__ == "__main__":
    unittest.main()
