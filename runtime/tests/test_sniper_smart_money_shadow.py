from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "20261219180100_sniper_smart_money_copy_shadow.sql"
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

    def test_smart_money_signals_must_pass_shared_discovery_gates(self):
        sql = MIGRATION.read_text(encoding="utf-8").lower()
        signal_insert = sql.split(
            "insert into public.sniper_smart_money_copy_signals", 1
        )[1].split("get diagnostics v_signals", 1)[0]
        self.assertIn("perform public.sniper_discovery_refresh_metrics()", sql)
        self.assertIn("join public.sniper_discovery_candidates dc", signal_insert)
        self.assertIn("dc.shadow_eligible is true", signal_insert)
        self.assertIn("dc.status='shadow_eligible'", signal_insert)
        self.assertIn("dc.last_seen_at >= pg_catalog.now()-interval '10 minutes'", signal_insert)
        for gate in (
            "dc.liquidity_usd >= 5000",
            "dc.volume_h1_usd >= 3000",
            "dc.buys_m5 >= 4",
            "dc.independent_buyers_5m >= 3",
            "dc.buys_m5 > dc.sells_m5",
            "dc.buy_sol_5m >= 1.5 * greatest(dc.sell_sol_5m,0.001)",
            "dc.max_buyer_share_5m <= 0.65",
            "dc.change_m5_pct > 0",
            "dc.change_m5_pct <= 25",
        ):
            with self.subTest(gate=gate):
                self.assertIn(gate, signal_insert)

    def test_discovery_worker_delegates_smart_money_to_neon_only(self):
        source = WORKER.read_text(encoding="utf-8")
        worker_start = source.index("async def _general_discovery_worker(")
        worker_end = source.index("async def _discovery_pair_prices(", worker_start)
        worker = source[worker_start:worker_end]
        self.assertNotIn("rpc/sniper_smart_money_refresh", source)
        self.assertNotIn("_refresh_smart_money_phases", source)
        self.assertNotIn("sniper_smart_money_source_settings", worker)
        self.assertIn('feed_state.get("smartMoneyShadowStatus")', worker)
        self.assertIn('feed_state.get("smartMoneyIngestionStatus")', worker)
        self.assertNotIn("sniper_smart_money_shadow_positions", worker)


if __name__ == "__main__":
    unittest.main()
