import unittest

from sniper_neon_archive import TABLES, _adapt_value, _clean_interval, _insert_sql, archive_once


class NeonArchiveTests(unittest.IsolatedAsyncioTestCase):
    def test_interval_is_bounded(self):
        self.assertEqual(_clean_interval(5), 60)
        self.assertEqual(_clean_interval(300), 300)
        self.assertEqual(_clean_interval(9000), 3600)

    def test_postgrest_json_values_are_adapted_for_asyncpg(self):
        import json
        from datetime import datetime, timezone

        payload = {"gmgn": {"event_id": 123}}
        self.assertEqual(json.loads(_adapt_value("source_details", payload)), payload)
        parsed = _adapt_value("updated_at", "2026-12-19T20:02:32.214401+00:00")
        self.assertIsInstance(parsed, datetime)
        self.assertEqual(parsed.tzinfo, timezone.utc)

    def test_trade_observations_use_signature_idempotency(self):
        sql = _insert_sql(TABLES["sniper_smart_money_trade_observations"])
        self.assertIn("ON CONFLICT (signature) DO UPDATE", sql)

    def test_discovery_rows_are_append_only_snapshots(self):
        sql = _insert_sql(TABLES["sniper_discovery_candidates"])
        self.assertIn("captured_at", sql)
        self.assertNotIn("ON CONFLICT", sql)

    async def test_source_failure_is_isolated(self):
        class Connection:
            async def fetchrow(self, _query):
                return None
            def transaction(self):
                return self
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            async def execute(self, *_args):
                raise RuntimeError("neon down")
        class Acquire:
            async def __aenter__(self):
                return Connection()
            async def __aexit__(self, *args):
                return False
        class Pool:
            def acquire(self):
                return Acquire()
        async def request(method, path, *, payload=None, params=None):
            if path == "sniper_discovery_candidates":
                return [{"mint": "mint", "updated_at": "2026-12-19T00:00:00Z"}]
            return []
        result = await archive_once(request, Pool())
        self.assertEqual(result["sniper_discovery_candidates"], -1)
        self.assertEqual(result["sniper_smart_money_trade_observations"], 0)
        self.assertEqual(result["sniper_smart_money_wallet_scores"], 0)
        self.assertEqual(result["sniper_smart_money_copy_signals"], 0)


if __name__ == "__main__":
    unittest.main()
