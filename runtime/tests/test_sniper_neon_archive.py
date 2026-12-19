import unittest
from datetime import datetime, timezone

from sniper_neon_archive import (
    TABLES, _adapt_value, _clean_interval, _insert_sql, archive_once,
)


class NeonArchiveTests(unittest.IsolatedAsyncioTestCase):
    def test_interval_is_bounded(self):
        self.assertEqual(_clean_interval(5), 60)
        self.assertEqual(_clean_interval(300), 300)
        self.assertEqual(_clean_interval(9000), 3600)

    def test_postgrest_values_are_adapted(self):
        import json
        payload = {"gmgn": {"event_id": 123}}
        self.assertEqual(json.loads(_adapt_value("source_details", payload)), payload)
        parsed = _adapt_value("updated_at", "2026-12-19T20:02:32.214401+00:00")
        self.assertIsInstance(parsed, datetime)
        self.assertEqual(parsed.tzinfo, timezone.utc)

    def test_trade_observations_are_idempotent(self):
        self.assertIn("ON CONFLICT (signature) DO UPDATE",
                      _insert_sql(TABLES["sniper_smart_money_trade_observations"]))

    def test_discovery_snapshots_have_stable_deduplication(self):
        sql = _insert_sql(TABLES["sniper_discovery_candidates"])
        self.assertIn("ON CONFLICT (mint, source_updated_at) DO NOTHING", sql)
        self.assertIn("captured_at", sql)

    async def test_persisted_cursor_drives_keyset_page_and_advances_atomically(self):
        class Connection:
            def __init__(self, state):
                self.state = state
                self.executed = []
            async def fetchrow(self, query, *args):
                self.state["read_query"] = query
                return self.state.get("cursor")
            def transaction(self):
                return self
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            async def execute(self, query, *args):
                self.executed.append((query, args))
                self.state.setdefault("writes", []).append((query, args))
        class Acquire:
            def __init__(self, conn):
                self.conn = conn
            async def __aenter__(self):
                return self.conn
            async def __aexit__(self, *args):
                return False
        class Pool:
            def __init__(self, state):
                self.conn = Connection(state)
                self.state = state
            def acquire(self):
                return Acquire(self.conn)

        state = {"cursor": {"cursor_ts": datetime(2026, 12, 19, tzinfo=timezone.utc),
                            "cursor_key": "old-mint"}}
        requested = []
        async def request(method, path, *, payload=None, params=None):
            requested.append((path, params))
            if path == "sniper_discovery_candidates":
                return [{"mint": "new-mint", "updated_at": "2026-12-20T00:00:00Z"}]
            return []
        result = await archive_once(request, Pool(state))
        self.assertEqual(result["sniper_discovery_candidates"], 1)
        discovery_params = requested[0][1]
        self.assertIn("updated_at.gt.2026-12-19T00:00:00+00:00", discovery_params["or"])
        self.assertIn("mint.gt.old-mint", discovery_params["or"])
        self.assertTrue(any("INSERT INTO analytics.archive_progress" in q
                            for q, _ in state["writes"]))

    async def test_empty_page_marks_backfill_complete_without_losing_cursor(self):
        class Connection:
            async def fetchrow(self, query, *args):
                return {"cursor_ts": datetime(2026, 12, 19, tzinfo=timezone.utc),
                        "cursor_key": "last-key"}
            def transaction(self):
                return self
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            async def execute(self, query, *args):
                self.query = query
                self.args = args
        class Acquire:
            def __init__(self, conn): self.conn = conn
            async def __aenter__(self): return self.conn
            async def __aexit__(self, *args): return False
        class Pool:
            def __init__(self): self.conn = Connection()
            def acquire(self): return Acquire(self.conn)
        pool = Pool()
        async def request(*_args, **_kwargs): return []
        result = await archive_once(request, pool)
        self.assertEqual(result["sniper_smart_money_trade_observations"], 0)
        self.assertIn("backfill_complete=TRUE", pool.conn.query)
        self.assertEqual(pool.conn.args[0], "sniper_smart_money_copy_signals")

    async def test_source_failure_is_isolated(self):
        class Connection:
            async def fetchrow(self, *_args):
                return None
            def transaction(self): return self
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def execute(self, query, *_args):
                if "INSERT INTO analytics.archive_progress" not in query:
                    raise RuntimeError("neon down")
        class Acquire:
            async def __aenter__(self): return Connection()
            async def __aexit__(self, *args): return False
        class Pool:
            def acquire(self): return Acquire()
        async def request(method, path, *, payload=None, params=None):
            if path == "sniper_discovery_candidates":
                return [{"mint": "mint", "updated_at": "2026-12-19T00:00:00Z"}]
            return []
        result = await archive_once(request, Pool())
        self.assertEqual(result["sniper_discovery_candidates"], -1)
        self.assertEqual(result["sniper_smart_money_trade_observations"], 0)
        self.assertEqual(result["sniper_smart_money_wallet_scores"], 0)
        self.assertEqual(result["sniper_smart_money_copy_signals"], 0)


    async def test_multiple_pages_timestamp_ties_and_restart_resume(self):
        """A 251-row source with one timestamp resumes by key after a new pool."""
        stamp = "2026-12-19T20:00:00Z"
        rows = [
            {"mint": f"mint-{i:04d}", "updated_at": stamp}
            for i in range(251)
        ]
        state = {"cursor": {}, "archived": set(), "completed": set()}
        requested_page_sizes = []

        class Connection:
            def __init__(self, shared):
                self.shared = shared
            async def fetchrow(self, _query, *args):
                return self.shared["cursor"].get(args[0])
            def transaction(self): return self
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def execute(self, query, *args):
                if "INSERT INTO analytics.sniper_discovery_snapshots" in query:
                    self.shared["archived"].add(args[0])
                if "INSERT INTO analytics.archive_progress" not in query:
                    return
                source = args[0]
                if "cursor_ts" in query:
                    self.shared["cursor"][source] = {
                        "cursor_ts": args[1], "cursor_key": args[2]
                    }
                    self.shared["completed"].discard(source)
                else:
                    self.shared["completed"].add(source)

        class Acquire:
            def __init__(self, conn): self.conn = conn
            async def __aenter__(self): return self.conn
            async def __aexit__(self, *args): return False

        class Pool:
            def __init__(self, shared): self.conn = Connection(shared)
            def acquire(self): return Acquire(self.conn)

        async def request(method, path, *, payload=None, params=None):
            if path != "sniper_discovery_candidates":
                return []
            cursor = None
            if params and "or" in params:
                import re
                match = re.search(r"mint\\.gt\\.(mint-\\d+)", params["or"])
                if match:
                    cursor = match.group(1)
            page = [row for row in rows if cursor is None or row["mint"] > cursor][:250]
            requested_page_sizes.append(len(page))
            return page

        # First page, then resume from persisted state using a fresh pool.
        first = await archive_once(request, Pool(state))
        second = await archive_once(request, Pool(state))
        third = await archive_once(request, Pool(state))

        self.assertEqual(first["sniper_discovery_candidates"], 250)
        self.assertEqual(second["sniper_discovery_candidates"], 1)
        self.assertEqual(third["sniper_discovery_candidates"], 0)
        self.assertEqual(requested_page_sizes, [250, 1, 0])
        self.assertEqual(len(state["archived"]), 251)
        self.assertIn("sniper_discovery_candidates", state["completed"])


    async def test_completed_backfill_uses_separate_bounded_reconciliation_cursor(self):
        started = datetime(2026, 12, 1, tzinfo=timezone.utc)
        progress = {
            "cursor_ts": datetime(2026, 11, 1, tzinfo=timezone.utc),
            "cursor_key": "old-main-cursor",
            "backfill_complete": True,
            "reconcile_cursor_ts": None,
            "reconcile_cursor_key": None,
            "reconcile_started_at": started,
        }
        requests = []
        writes = []

        class Connection:
            async def fetchrow(self, *_args): return progress
            def transaction(self): return self
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def execute(self, query, *args): writes.append((query, args))

        class Acquire:
            async def __aenter__(self): return Connection()
            async def __aexit__(self, *args): return False

        class Pool:
            def acquire(self): return Acquire()

        async def request(method, path, *, payload=None, params=None):
            requests.append((path, params))
            if path == "sniper_discovery_candidates":
                return [{"mint": "late-mint", "updated_at": "2026-12-10T00:00:00Z"}]
            return []

        result = await archive_once(request, Pool())
        self.assertEqual(result["sniper_discovery_candidates"], 1)
        discovery_params = requests[0][1]
        self.assertEqual(discovery_params["updated_at"], "gte.2026-12-01T00:00:00+00:00")
        self.assertNotIn("old-main-cursor", discovery_params.get("or", ""))
        reconcile_write = next(q for q, _ in writes if "reconcile_cursor_ts=$2" in q)
        self.assertIn("reconcile_started_at=COALESCE", reconcile_write)


if __name__ == "__main__":
    unittest.main()
