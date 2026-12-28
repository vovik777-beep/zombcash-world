from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
SQL = (ROOT / 'supabase/migrations/20261228100000_sniper_storage_safety.sql').read_text()
FEED = (ROOT / 'runtime/sniper_launch_feed.py').read_text()


class StorageSafetyTests(unittest.TestCase):
    def test_bounded_maintenance_and_original_lifetimes(self):
        self.assertIn("sniper_first_launch_buys_prune(1024)", SQL)
        self.assertIn("sniper-token-trades-retention','* * * * *'", SQL)
        self.assertIn("interval '3 hours'", SQL)
        self.assertIn("interval '24 hours'", SQL)
        self.assertGreaterEqual(SQL.count("FOR UPDATE SKIP LOCKED"), 3)
        self.assertIn("SET statement_timeout", SQL)
        self.assertIn("d.end_time < now()-interval '48 hours'", SQL)

    def test_market_pressure_never_purges_financial_records(self):
        self.assertNotIn("DELETE FROM sniper.positions", SQL)
        self.assertNotIn("DELETE FROM sniper.live_orders", SQL)
        self.assertNotIn("DELETE FROM sniper.wallet_transactions", SQL)
        self.assertIn("pg_database_size", SQL)
        self.assertIn("pg_total_relation_size", SQL)
        self.assertIn("sum(size)", SQL)
        self.assertIn("pg_catalog.pg_ls_waldir()", SQL)
        self.assertIn("insufficient_privilege", SQL)
        self.assertIn("db_bytes >= 1073741824", SQL)
        self.assertIn("market_bytes >= 536870912", SQL)
        self.assertIn("db_bytes+wal_bytes >= 4294967296", SQL)
        self.assertIn("public.sniper_gmgn_signal_events", SQL)
        self.assertIn("sniper_gmgn_events_prune(1000)", SQL)
        self.assertIn("sniper_discovery_metrics_refresh_job()", SQL)
        self.assertIn("wal_bytes >= 3221225472", SQL)
        self.assertIn("REVOKE ALL ON FUNCTION public.sniper_market_storage_health()", SQL)
        self.assertIn('return mint in FEED_STATE.get("_shrineProtectedMints", ())', FEED)
        self.assertIn('item[0].get("mint") in protected', FEED)


if __name__ == '__main__':
    unittest.main()
