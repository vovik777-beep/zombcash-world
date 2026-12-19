from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "20261220100000_sniper_smart_money_copy_shadow.sql"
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

    def test_worker_calls_smart_money_after_discovery_metrics(self):
        source = WORKER.read_text(encoding="utf-8")
        metrics = source.index('rpc/sniper_discovery_refresh_metrics')
        smart_money = source.index('rpc/sniper_smart_money_refresh')
        self.assertGreater(smart_money, metrics)
        self.assertIn('feed_state["smartMoneyStatus"] = smart_money_status', source)
        self.assertIn('smart_money_status = "unavailable"', source)
        self.assertIn('SmartMoney] Shadow refresh unavailable', source)


if __name__ == "__main__":
    unittest.main()
