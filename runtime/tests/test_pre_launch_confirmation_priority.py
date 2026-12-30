import pathlib
import unittest


ROOT = pathlib.Path(__file__).parents[2]


class PreLaunchConfirmationPriorityTests(unittest.TestCase):
    def test_confirmation_and_retry_rpcs_use_buy_top_priority(self):
        source = (ROOT / "runtime" / "pre_launch_shredstream.py").read_text(encoding="utf-8")
        self.assertIn('priority_context("buy_top")', source)
        self.assertNotIn('priority_context("buy")', source)

    def test_attributed_pending_rpc_keeps_market_storage_pressure_guard(self):
        source = (ROOT / "runtime" / "api_server.py").read_text(encoding="utf-8")
        self.assertIn('"rpc/sniper_pre_launch_create_pending_with_attribution"', source)
        self.assertIn('if not _market_storage_available() and path.split("?", 1)[0] in _MARKET_CANDIDATE_RPCS:', source)

    def test_handoff_exception_message_is_sanitized_before_persistence(self):
        from sniper_live_engine import _safe_pre_launch_exception_message
        message = _safe_pre_launch_exception_message(RuntimeError(
            "request failed https://rpc.example/path api_key=super-secret "
            "wallet=5HaD3UwJu14DQpQZWMn7CnqBQNAySuZwnaC9srifgWjy"
        ))
        self.assertIn("[url]", message)
        self.assertIn("api_key=[redacted]", message)
        self.assertIn("[identifier]", message)
        self.assertNotIn("super-secret", message)
        self.assertNotIn("5HaD3UwJu14DQpQZWMn7CnqBQNAySuZwnaC9srifgWjy", message)

    def test_unsupported_quote_is_a_completed_guard_rejection_not_handoff_error(self):
        source = (ROOT / "runtime" / "sniper_live_engine.py").read_text(encoding="utf-8")
        self.assertIn('"pump_curve_non_sol_quote_unsupported"', source)
        self.assertIn('"shrine_prelaunch_non_sol_quote_unsupported"', source)
        self.assertIn('"guard_rejected", code', source)
        self.assertIn('action="complete", details=details', source)


    def test_prelaunch_ready_target_query_and_buy_handoff_use_buy_top_priority(self):
        source = (ROOT / "runtime" / "sniper_live_engine.py").read_text(encoding="utf-8")
        ready = source[source.index('"rpc/sniper_pre_launch_ready_targets"') - 160:
                       source.index('"rpc/sniper_pre_launch_ready_targets"') + 180]
        handoff = source[source.index("result = await submit_live_order(") - 100:
                         source.index("result = await submit_live_order(") + 160]
        self.assertIn('priority_context("buy_top")', ready)
        self.assertIn('priority_context("buy_top")', handoff)


    def test_queue_saturation_is_reported_as_stable_error_code(self):
        source = (ROOT / "runtime" / "pre_launch_shredstream.py").read_text(encoding="utf-8")
        self.assertIn('"supabase request queue saturated": "supabase_request_queue_saturated"', source)
        self.assertIn('error_code = _pre_launch_error_code(exc)', source)
        self.assertIn('confirmation worker failed error_code=%s', source)


if __name__ == "__main__":
    unittest.main()
