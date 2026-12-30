import pathlib
import unittest


ROOT = pathlib.Path(__file__).parents[2]


class PreLaunchPendingAttributionTests(unittest.TestCase):
    def test_pending_rpc_returns_attribution_without_changing_original_rpc(self):
        migration = (
            ROOT / "runtime" / "supabase" / "migrations"
            / "20261230040000_pre_launch_pending_with_attribution.sql"
        ).read_text(encoding="utf-8").lower()
        self.assertIn("sniper_pre_launch_create_pending_with_attribution", migration)
        self.assertIn("returns table(", migration)
        self.assertIn("attribution jsonb", migration)
        self.assertIn("coalesce(e.attribution, '{}'::jsonb)", migration)
        self.assertIn("e.received_at >= clock_timestamp() - interval '30 seconds'", migration)
        self.assertIn("e.confirmation_retry_after <= clock_timestamp()", migration)
        self.assertIn("order by e.received_at desc, e.id desc", migration)
        self.assertIn("to service_role", migration)
        self.assertIn("from public, anon, authenticated", migration)

    def test_worker_calls_attribution_rpc_and_confirmation_consumes_protocol(self):
        source = (ROOT / "runtime" / "pre_launch_shredstream.py").read_text(encoding="utf-8")
        self.assertIn('"rpc/sniper_pre_launch_create_pending_with_attribution"', source)
        self.assertIn('row.get("attribution")', source)
        self.assertIn('attribution.get("launch_protocol")', source)
        self.assertIn('attribution.get("quote_mint")', source)
        self.assertIn('_get_shrine_launchpad_pool_state(expected_pool, launch_protocol)', source)

    def test_pumpportal_400_diagnostics_capture_safe_request_metadata(self):
        source = (ROOT / "runtime" / "sniper_execution.py").read_text(encoding="utf-8")
        self.assertIn("PumpPortal HTTP 400 build diagnostics", source)
        for field in ("pool=%s", "amount=%s", "denominated_in_sol=%s",
                      "slippage_pct=%s", "priority_fee_sol=%s",
                      "response_bytes=%s", "provider_request_id=%s"):
            self.assertIn(field, source)

    def test_pool_verification_emits_exact_fail_closed_reason(self):
        source = (ROOT / "runtime" / "pre_launch_shredstream.py").read_text(encoding="utf-8")
        for reason in (
            "pool_account_not_found",
            "pool_owner_mismatch",
            "pool_account_data_encoding_invalid",
            "pool_account_data_too_short",
        ):
            self.assertIn(reason, source)


if __name__ == "__main__":
    unittest.main()
