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

    def test_queue_saturation_is_reported_as_stable_error_code(self):
        source = (ROOT / "runtime" / "pre_launch_shredstream.py").read_text(encoding="utf-8")
        self.assertIn('"supabase request queue saturated": "supabase_request_queue_saturated"', source)
        self.assertIn('error_code = _pre_launch_error_code(exc)', source)
        self.assertIn('confirmation worker failed error_code=%s', source)


if __name__ == "__main__":
    unittest.main()
