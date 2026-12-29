"""Offline execution of the production queue and cache key, with no RPC clients."""
import ast
import collections
import pathlib
import types
import unittest
from datetime import datetime, timezone

from sniper_signal_capture import SignalCapturePolicy

ROOT = pathlib.Path(__file__).resolve().parents[1]


def load_functions(filename, names, namespace):
    tree = ast.parse((ROOT / filename).read_text(encoding="utf-8"))
    selected = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in names:
            selected.append(node)
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) and node.targets[0].id in names:
            selected.append(node)
    exec(compile(ast.Module(body=selected, type_ignores=[]), filename, "exec"), namespace)
    return namespace


class DexWatchRotation(unittest.TestCase):
    def setUp(self):
        self.now = 1000
        self.state = {"firstBuyOnlyEnabled": True, "dexLiveCaptureEnabled": True}
        self.capture = SignalCapturePolicy(self.state, lambda *a: True, now_ms=lambda: self.now * 1000)
        self.enqueued = []
        self.namespace = load_functions("sniper_discovery_feed.py", {
            "_queue_discovery_subscriptions", "_rank_dex_discovery_watch_targets",
            "_dex_discovery_watch_priority", "_num", "DEX_DISCOVERY_REWATCH_SECONDS",
            "DISCOVERY_SUBSCRIPTION_TTL_SECONDS", "DISCOVERY_SUBSCRIPTION_BATCH",
            "DISCOVERY_SUBSCRIPTION_WINDOW_SECONDS",
        }, {
            "time": types.SimpleNamespace(monotonic=lambda: self.now, time=lambda: self.now),
            "datetime": datetime,
            "timezone": timezone,
            "DEX_MAX_ACTIVE_MINTS": 12,
            "DISCOVERY_SUBSCRIPTION_WINDOW_SECONDS": 120,
            "_DISCOVERY_SUBSCRIPTION_UNTIL": {},
            "_OTHER_SUBSCRIPTION_TIMES": collections.deque(),
            "_GMGN_SUBSCRIPTION_TIMES": collections.deque(),
            "DISCOVERY_SUBSCRIPTION_BATCH": 30,
            "shrine_socket_shard_index": lambda mint, count: 0,
            "discovery_source_enabled": lambda *a: True,
            "enqueue_fresh_launch_mint": lambda q, mint, *a: self.enqueued.append(mint) or True,
        })
        self.rows = [{"mint": ch * 32, "source_key": "dexscreener_active"} for ch in "ABCDEFGHJKLMNPQRSTUVWXYZ"]

    def sweep(self):
        return self.namespace["_queue_discovery_subscriptions"](self.rows, [object()], self.state, 1, capture_policy=self.capture)

    def test_already_watched_top_four_do_not_starve_next_four(self):
        self.assertEqual(self.sweep(), 4)
        self.now += 30
        self.assertEqual(self.sweep(), 4)
        self.assertEqual(self.enqueued, [r["mint"] for r in self.rows[:8]])

    def test_rewatch_after_60_seconds_preserves_capture_width(self):
        self.rows = self.rows[:1]
        self.assertEqual(self.sweep(), 1)
        mint = self.rows[0]["mint"]
        self.now += 46
        self.assertFalse(self.capture.raw_wanted(mint))
        self.assertEqual(self.sweep(), 0)
        self.now += 14
        self.assertEqual(self.sweep(), 1)
        self.assertTrue(self.capture.raw_wanted(mint))

    def test_rate_limit_never_exceeds_twenty_in_120_seconds(self):
        for _ in range(5):
            # Isolate the rolling subscription quota from the separate 12-mint
            # active-tape cap; the active window is tested independently.
            self.capture.dex.clear()
            self.assertEqual(self.sweep(), 4)
            self.now += 10
        self.assertEqual(self.sweep(), 0)
        self.assertEqual(len(self.enqueued), 20)
        self.state["dexLiveCaptureEnabled"] = False
        self.now += 120
        self.assertEqual(self.sweep(), 0)

    def test_terminal_cache_key_separates_strategy(self):
        fn = load_functions("sniper_live_engine.py", {"_entry_cycle_key"}, {})["_entry_cycle_key"]
        row = {"telegram_id": 1, "mint": self.rows[0]["mint"], "launch_at": "same"}
        self.assertNotEqual(fn({**row, "execution_route": "jupiter"}), fn({**row, "execution_route": "boost_listing"}))
        self.assertNotEqual(fn({**row, "execution_route": "pump"}), fn({**row, "execution_route": "pump", "_candidate_feed": "sniper_first_launch_event_candidates"}))


if __name__ == "__main__":
    unittest.main()
