from pathlib import Path
import unittest


SOURCE = (
    Path(__file__).resolve().parents[1] / "api_server.py"
).read_text(encoding="utf-8")


class SupabaseOutageBackoffTests(unittest.TestCase):
    def test_pool_concurrency_is_bounded_for_the_shared_small_database(self):
        self.assertIn("_SUPABASE_REQUEST_LIMIT = asyncio.Semaphore(2)", SOURCE)

    def test_timeout_backoff_is_exponential_and_longer_than_a_single_poll_cycle(self):
        self.assertIn("_SUPABASE_TIMEOUT_BACKOFF_SECONDS = 15.0", SOURCE)
        self.assertIn("delay = min(300.0, max(15.0, _SUPABASE_TIMEOUT_BACKOFF_SECONDS))", SOURCE)
        self.assertIn("_SUPABASE_TIMEOUT_BACKOFF_SECONDS = min(300.0, delay * 2.0)", SOURCE)

    def test_queued_requests_recheck_the_circuit_after_acquiring_a_slot(self):
        self.assertIn("asyncio.wait_for(_SUPABASE_REQUEST_LIMIT.acquire(), timeout=3.0)", SOURCE)
        self.assertIn("Recheck after acquiring the slot", SOURCE)
        self.assertIn("if time.monotonic() < _SUPABASE_TIMEOUT_RETRY_AFTER:", SOURCE)


if __name__ == "__main__":
    unittest.main()
