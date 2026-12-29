from pathlib import Path
import unittest


class SniperLiveExternalSellChainHistoryFallbackMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261229070000_sniper_live_external_sell_chain_history_fallback.sql"
        ).read_text(encoding="utf-8")

    def test_candidate_rpc_keeps_feed_candidates_and_emits_missing_feed_fallback_rows(self):
        self.assertIn("LEFT JOIN LATERAL", self.migration)
        self.assertIn("event.signature", self.migration)
        self.assertIn("coalesce(event.event_at, failed.created_at)", self.migration)
        self.assertIn("o.error_code = 'confirmed_sell_chain_failure'", self.migration)
        self.assertIn("o.amount = p.quantity", self.migration)
        self.assertIn("WHERE p.status = 'open'", self.migration)
        self.assertNotIn("p.status IN ('open','parked')", self.migration)

    def test_chain_reconciled_event_rpc_is_idempotent_and_wallet_bound(self):
        self.assertIn("'chain_reconciled'::text", self.migration)
        self.assertIn("ON CONFLICT (signature) DO NOTHING", self.migration)
        self.assertIn("chain_reconciled_trade_wallet_not_active", self.migration)
        self.assertIn("signature_conflicts_with_existing_trade_event", self.migration)
        self.assertIn("GRANT EXECUTE ON FUNCTION public.sniper_live_external_sell_trade_event_record", self.migration)

    def test_existing_trade_sources_are_preserved(self):
        for source in ("pumpdev", "pumpportal", "shrine", "helius_standard_ws", "legacy_unattributed"):
            self.assertIn(f"'{source}'::text", self.migration)


if __name__ == "__main__":
    unittest.main()
