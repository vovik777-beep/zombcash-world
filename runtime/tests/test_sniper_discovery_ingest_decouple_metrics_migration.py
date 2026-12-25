from pathlib import Path
import unittest


class DiscoveryIngestDecoupledMetricsTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        self.migration = (root / "supabase" / "migrations" /
            "20261226020000_sniper_discovery_ingest_decouple_metrics.sql").read_text(encoding="utf-8")

    def test_ingest_only_upserts_candidates(self):
        ingest = self.migration.split("CREATE OR REPLACE FUNCTION public.sniper_discovery_ingest_batch", 1)[1]
        ingest = ingest.split("$function$;", 1)[0]
        self.assertIn("sniper_discovery_upsert_batch(p_rows)", ingest)
        self.assertNotIn("sniper_discovery_refresh_metrics", ingest)
        self.assertNotIn("FOR UPDATE", ingest)

    def test_metrics_keep_one_minute_schedule(self):
        self.assertIn("sniper_discovery_metrics_refresh_job()", self.migration)
        self.assertIn("'sniper-discovery-metrics-refresh'", self.migration)
        self.assertIn("'* * * * *'", self.migration)
        self.assertIn("sniper_discovery_refresh_metrics()", self.migration)

    def test_refresh_job_prevents_overlap_and_updates_timestamp(self):
        self.assertIn("pg_try_advisory_xact_lock(83204926::bigint)", self.migration)
        self.assertIn("last_metrics_refresh_at = pg_catalog.clock_timestamp()", self.migration)

    def test_no_trading_or_candidate_qualification_changes(self):
        for forbidden in ("sniper_live_", "sniper_first_launch_", "sniper_trade_upsert",
                          "UPDATE public.sniper_discovery_candidates", "shadow_eligible ="):
            self.assertNotIn(forbidden, self.migration)


if __name__ == "__main__":
    unittest.main()
