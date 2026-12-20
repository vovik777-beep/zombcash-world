from pathlib import Path
import ast
import asyncio
import unittest


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "20261219180100_sniper_smart_money_copy_shadow.sql"
WORKER = ROOT / "sniper_discovery_feed.py"


def _load_refresh_helper():
    # The lightweight shadow workflow intentionally installs no runtime dependencies.
    module = ast.parse(WORKER.read_text(encoding="utf-8"))
    node = next(item for item in module.body
                if isinstance(item, ast.AsyncFunctionDef) and item.name == "_refresh_smart_money_phases")
    namespace = {"asyncio": asyncio}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(WORKER), "exec"), namespace)
    return namespace["_refresh_smart_money_phases"]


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

    def test_smart_money_source_uses_persistent_ui_setting(self):
        source = WORKER.read_text(encoding="utf-8")
        self.assertIn('"sniper_smart_money_source_settings"', source)
        self.assertIn('"select": "enabled"', source)
        self.assertIn('if not smart_money_enabled:', source)
        self.assertIn('feed_state["smartMoneyStatus"] = "disabled"', source)
        self.assertNotIn('await _run_smart_money_shadow_positions(supabase_request, feed_state)', source)
        self.assertNotIn('sniper_smart_money_shadow_positions', source)

    def test_smart_money_source_setting_is_fail_closed(self):
        source = WORKER.read_text(encoding="utf-8")
        self.assertIn('smart_money_enabled = False', source)
        self.assertIn('feed_state["smartMoneyStatus"] = "settings_unavailable"', source)

    def test_worker_invokes_bounded_smart_money_refresh_once_per_sweep(self):
        source = WORKER.read_text(encoding="utf-8")
        worker_start = source.index("async def _general_discovery_worker(")
        worker_end = source.index("async def _discovery_pair_prices(", worker_start)
        worker = source[worker_start:worker_end]
        ingest = worker.index('rpc/sniper_discovery_ingest_batch')
        refresh = worker.index('await _refresh_smart_money_phases(supabase_request)')
        self.assertGreater(refresh, ingest)
        self.assertEqual(worker.count('await _refresh_smart_money_phases(supabase_request)'), 1)
        self.assertEqual(worker.count('_run_smart_money_shadow_positions('), 0)
        self.assertNotIn('sniper_smart_money_shadow_positions', worker)
        self.assertIn('feed_state["smartMoneyStatus"] = "shadow_collecting"', worker)
        self.assertIn('feed_state["smartMoneyStatus"] = "unavailable"', worker)
        self.assertIn('SmartMoney] Shadow refresh unavailable', worker)


class SmartMoneyRefreshPhaseTests(unittest.IsolatedAsyncioTestCase):
    async def _check(self, responses, expected_calls, expected_ingested, expected_wallets=0):
        calls = []
        async def request(method, path, payload):
            calls.append((method, path, payload))
            return responses[len(calls)-1]
        result = await _load_refresh_helper()(request)
        self.assertEqual(len(calls), expected_calls)
        self.assertTrue(all(call == ("POST", "rpc/sniper_smart_money_refresh", {}) for call in calls))
        self.assertEqual(result.get("ingested", 0), expected_ingested)
        self.assertEqual(result.get("wallets_updated", 0), expected_wallets)

    async def test_scoring_and_ingestion_separate_with_hard_limit(self):
        score = {"phase": "score", "ingested": 0, "wallets_updated": 68}
        full = {"phase": "ingest", "ingested": 1500, "batch_size": 1500}
        await self._check([score, full, full], 3, 3000, 68)
        await self._check([full, full], 2, 3000)

    async def test_partial_busy_and_legacy_stop_without_extra_requests(self):
        partial = {"phase": "ingest", "ingested": 28, "batch_size": 1500}
        await self._check([partial], 1, 28)
        await self._check([{"busy": True, "ingested": 0}], 1, 0)
        await self._check([{"ingested": 3000}], 1, 3000)


if __name__ == "__main__":
    unittest.main()
