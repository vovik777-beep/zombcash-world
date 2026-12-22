from pathlib import Path
import unittest
from supabase_circuit import SupabaseCircuit

SOURCE = (Path(__file__).resolve().parents[1] / "api_server.py").read_text(encoding="utf-8")


class SupabaseOutageBackoffTests(unittest.TestCase):
    def test_pool_concurrency_is_bounded_for_the_shared_small_database(self):
        self.assertIn("_SUPABASE_REQUEST_GATE = PriorityRequestGate(2)", SOURCE)

    def test_timeout_backoff_is_exponential_and_longer_than_a_single_poll_cycle(self):
        now = [0.]
        c = SupabaseCircuit(clock=lambda: now[0], jitter_ratio=0.0)
        self.assertTrue(c.fail("test", c.admit()))
        self.assertEqual(c.snapshot()["retryInSeconds"], 60)
        for previous, expected in ((60, 120), (120, 240), (240, 480), (480, 600), (600, 600)):
            now[0] += previous
            c.finish_probe(c.claim_probe(), ok=False)
            self.assertEqual(c.snapshot()["retryInSeconds"], expected)

    def test_queued_requests_recheck_the_circuit_after_acquiring_a_slot(self):
        transport = SOURCE.split("async def _supabase_request(", 1)[1].split("def _sniper_parse_paper_position", 1)[0]
        self.assertIn("asyncio.wait_for(_SUPABASE_REQUEST_GATE.acquire(), timeout=3.0)", transport)
        acquire = transport.index("_SUPABASE_REQUEST_GATE.acquire()")
        check = transport.index("_SUPABASE_CIRCUIT.admit(generation)", acquire)
        dispatch = transport.index("session.request(", check)
        self.assertLess(acquire, check)
        self.assertLess(check, dispatch)


if __name__ == "__main__":
    unittest.main()
