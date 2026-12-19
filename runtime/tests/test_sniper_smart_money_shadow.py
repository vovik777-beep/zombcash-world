from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "20261219180000_sniper_smart_money_copy_shadow.sql"
WORKER = ROOT / "sniper_discovery_feed.py"


class SmartMoneyShadowTests(unittest.TestCase):
    def test_migration_is_bounded_idempotent_and_shadow_only(self):
        sql = MIGRATION.read_text(encoding="utf-8").lower()
        self.assertIn("on conflict(signature) do nothing", sql)
        self.assertIn("limit 10000", sql)
        self.assertIn("interval '30 days'", sql)
        self.assertIn("closed_mints>=30", sql)
        self.assertIn("wins::numeric/greatest(closed_mints,1)>=0.55", sql)
        self.assertIn("'shadow_only'", sql)
        self.assertIn("'live_execution',false", sql)
        self.assertNotIn("insert into sniper.live_orders", sql)
        self.assertNotIn("sniper_live_order_prepare", sql)

    def test_worker_refreshes_smart_money_once_per_sweep(self):
        source = WORKER.read_text(encoding="utf-8")
        worker_start = source.index("async def social_discovery_worker(")
        worker_end = source.index("async def _discovery_pair_prices(", worker_start)
        worker = source[worker_start:worker_end]
        ingest = worker.index('rpc/sniper_discovery_ingest_batch')
        refresh = worker.index('rpc/sniper_smart_money_refresh')
        self.assertGreater(refresh, ingest)
        self.assertEqual(worker.count('rpc/sniper_smart_money_refresh'), 1)
        self.assertEqual(worker.count('_run_smart_money_shadow_positions('), 1)
        self.assertIn('feed_state["smartMoneyStatus"] = "shadow_collecting"', worker)
        self.assertIn('feed_state["smartMoneyStatus"] = "unavailable"', worker)
        self.assertIn('SmartMoney] Shadow refresh unavailable', worker)


if __name__ == "__main__":
    unittest.main()
