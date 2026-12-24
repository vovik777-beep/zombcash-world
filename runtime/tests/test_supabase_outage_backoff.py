from pathlib import Path
import unittest

SOURCE = (Path(__file__).resolve().parents[1] / "api_server.py").read_text(encoding="utf-8")


class SupabaseOutageBackoffTests(unittest.TestCase):
    def test_pool_concurrency_remains_bounded_for_the_shared_small_database(self):
        self.assertIn("_SUPABASE_REQUEST_GATE = PriorityRequestGate(3)", SOURCE)

    def test_circuit_breaker_is_fully_disabled(self):
        self.assertIn('class _DisabledSupabaseCircuit:', SOURCE)
        self.assertIn('"state": "disabled", "available": True', SOURCE)
        self.assertNotIn("from supabase_circuit import", SOURCE)
        self.assertNotIn("_supabase_recovery_worker", SOURCE)
        self.assertNotIn("_SUPABASE_PROBE_TASK", SOURCE)
        self.assertNotIn("_SUPABASE_CIRCUIT.admit(", SOURCE)
        self.assertNotIn("_SUPABASE_CIRCUIT.dispatch_delay(", SOURCE)
        self.assertNotIn("supabase_outage_reason(", SOURCE)

    def test_request_path_keeps_bounded_queue_but_has_no_outage_admission_gate(self):
        transport = SOURCE.split("async def _supabase_request(", 1)[1].split("def _sniper_parse_paper_position", 1)[0]
        self.assertIn("asyncio.wait_for(_SUPABASE_REQUEST_GATE.acquire(), timeout=3.0)", transport)
        self.assertNotIn("_SUPABASE_CIRCUIT.admit(", transport)
        self.assertNotIn("_SUPABASE_CIRCUIT.dispatch_delay(", transport)
        self.assertNotIn("dispatch_delay", transport)
        self.assertIn("session.request(", transport)


if __name__ == "__main__":
    unittest.main()
