from pathlib import Path
import unittest


class FirstLaunchBoundedEnrichmentRetryTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        self.migration = (root / "supabase" / "migrations" /
            "20261222233000_sniper_first_launch_bounded_enrichment_retry.sql").read_text(encoding="utf-8")
        self.runtime = (root / "sniper_discovery_feed.py").read_text(encoding="utf-8")

    def test_database_claim_is_limited_to_fresh_unenriched_first_buys(self):
        for fragment in (
            "f.aggregator_at IS NULL",
            "f.received_at>=clock_timestamp()-interval '25 seconds'",
            "f.event_at>=clock_timestamp()-interval '25 seconds'",
            "f.enrichment_attempts<4",
            "f.enrichment_last_attempt_at<=clock_timestamp()-interval '3 seconds'",
            "LIMIT p_limit",
            "FOR UPDATE SKIP LOCKED",
            "p_limit>16",
        ):
            self.assertIn(fragment, self.migration)

    def test_claim_increments_durable_attempt_counter(self):
        self.assertIn("enrichment_attempts=f.enrichment_attempts+1", self.migration)
        self.assertIn("enrichment_last_attempt_at=clock_timestamp()", self.migration)

    def test_runtime_polls_only_first_buy_rpc_with_bounded_batch_and_cadence(self):
        self.assertIn('rpc/sniper_first_launch_enrichment_claim_batch', self.runtime)
        self.assertIn('payload={"p_limit": 16}', self.runtime)
        self.assertIn("await asyncio.sleep(5)", self.runtime)
        self.assertIn("prewarm_lp=False", self.runtime)
        self.assertIn("if prewarm_lp:", self.runtime)
        self.assertIn('feed_state.get("firstBuyOnlyEnabled") is not True', self.runtime)

    def test_retry_updates_only_first_buy_snapshot_and_never_persists_trade_stream(self):
        worker = self.runtime.split("async def _first_buy_enrichment_retry_worker", 1)[1]
        worker = worker.split("\ndef _queue_discovery_subscriptions", 1)[0]
        self.assertIn('rpc/sniper_first_launch_buy_snapshot_batch', worker)
        self.assertNotIn("sniper_trade_upsert", worker)
        self.assertNotIn("token_trades", worker)
        self.assertNotIn("sniper_discovery_ingest_batch", worker)

    def test_retry_worker_is_cancelled_with_discovery_workers(self):
        self.assertIn("_first_buy_enrichment_retry_worker(launch_enabled, supabase_request, feed_state)", self.runtime)

    def test_database_failures_use_bounded_exponential_backoff(self):
        worker = self.runtime.split("async def _first_buy_enrichment_retry_worker", 1)[1]
        worker = worker.split("\\ndef _queue_discovery_subscriptions", 1)[0]
        self.assertIn("db_retry_delay = 5.0", worker)
        self.assertIn("db_retry_delay = min(60.0, db_retry_delay * 2.0)", worker)
        self.assertIn('if "supabase" in message or "timeout" in message:', worker)
        self.assertIn("db_retry_until = time.monotonic() + retry_for", worker)


if __name__ == "__main__":
    unittest.main()
