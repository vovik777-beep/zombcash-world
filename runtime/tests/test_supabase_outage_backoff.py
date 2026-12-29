from pathlib import Path
import unittest

SOURCE = (Path(__file__).resolve().parents[1] / "api_server.py").read_text(encoding="utf-8")


class SupabaseOutageBackoffTests(unittest.TestCase):
    def test_pool_concurrency_remains_bounded_for_the_shared_small_database(self):
        self.assertIn("_SUPABASE_REQUEST_GATE = PriorityRequestGate(3, reserved_sell_capacity=1)", SOURCE)

    def test_hard_outage_only_circuit_and_single_probe(self):
        self.assertIn("from supabase_circuit import SupabaseCircuit, supabase_hard_outage_reason", SOURCE)
        self.assertIn("_SUPABASE_PROBE_TASK = asyncio.create_task(_supabase_recovery_worker()", SOURCE)
        self.assertIn("supabase_hard_outage_reason(response.status, raw)", SOURCE)
        self.assertNotIn("class _DisabledSupabaseCircuit", SOURCE)
        self.assertIn("_SUPABASE_CIRCUIT.require_initial_probe()", SOURCE)
        self.assertIn('"sniper_gmgn_signal_events"', SOURCE)
        self.assertNotIn("response.status == 404 and probing", SOURCE)

    def test_request_path_keeps_bounded_queue_and_generation_guard(self):
        transport = SOURCE.split("async def _supabase_request(", 1)[1].split("def _sniper_parse_paper_position", 1)[0]
        self.assertIn("asyncio.wait_for(_SUPABASE_REQUEST_GATE.acquire(), timeout=3.0)", transport)
        self.assertIn("_SUPABASE_CIRCUIT.admit(generation)", transport)
        self.assertIn("_SUPABASE_CIRCUIT.dispatch_delay(generation)", transport)
        self.assertIn("session.request(", transport)
        self.assertIn("_MARKET_CANDIDATE_RPCS", transport)


if __name__ == "__main__":
    unittest.main()
