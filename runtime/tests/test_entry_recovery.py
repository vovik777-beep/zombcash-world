"""Offline tests for the live entry scheduler and Shrine pause behavior."""
import ast
import asyncio
import logging
import inspect
import math
import os
import time
import uuid
import unittest
from decimal import Decimal
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

ROOT = Path(__file__).resolve().parents[1]


def extract(filename, names, initial):
    tree = ast.parse((ROOT / filename).read_text())
    nodes = [node for node in tree.body if
             isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names
             or isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names for t in node.targets)
             or isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id in names]
    ns = dict(globals(), **initial)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), filename, "exec"), ns)
    return ns


async def unused(*args, **kwargs):
    raise AssertionError("unexpected network request")


async def allow_vertical_guard(*args, **kwargs):
    return "allow"


class EntryRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ns = extract("sniper_live_engine.py", {
            "_MAYHEM_REFUSALS", "_MAYHEM_REFUSAL_TTL", "_MAYHEM_REFUSAL_LIMIT",
            "_TERMINAL_ENTRY_CYCLES", "_TERMINAL_ENTRY_CYCLE_TTL", "_entry_cycle_key",
            "_entry_cycle_cached", "_remember_terminal_entry_cycle", "_entry_scheduler_eligible",
            "_mayhem_refused", "_remember_mayhem_refusal", "_parse_datetime",
            "_select_live_entry_candidates", "_boost_listing_order_ids", "_is_gecko_gmgn_cto_combo",
            "_live_entry_lot_size", "process_live_entry_candidates",
            "_LIVE_PROFITABILITY_CACHE", "_live_performance_snapshot", "_LIVE_SOURCE_FAMILIES",
            "_shrunk_live_performance", "_live_candidate_source_keys",
            "_source_profitability_priority", "_route_profitability_priority", "_profitability_lane", "_entry_risk_budget",
            "_candidate_profitability_priority", "_candidate_request_priority", "_candidate_priority_sort_key",
            "_submit_live_candidate_order", "_boost_candidate_priority",
            "LIVE_ENTRY_MAX_LATEST_TRADE_AGE_SECONDS", "_LIVE_DB_HEALTH_CACHE",
            "_LIVE_DB_HEALTH_INFLIGHT", "_LIVE_DB_HEALTH_SUCCESS_TTL_SECONDS",
            "_LIVE_DB_HEALTH_FAILURE_TTL_SECONDS", "get_live_database_health",
        }, {"_live_vertical_reversal_guard": allow_vertical_guard, "submit_live_order": unused,
            "is_pumpfun_mint": lambda _: True, "experimental_entry_enabled": lambda: True,
            "log": logging.getLogger(__name__)})
        now = datetime.now(timezone.utc)
        self.row = {"telegram_id": 1, "mint": "examplepump", "launch_at": (now-timedelta(seconds=5)).isoformat(),
                    "entry_at": now.isoformat(), "max_trade_sol": 0.002, "execution_route": "boost_listing"}

    async def test_rejected_candidate_never_takes_scheduler_slot(self):
        self.ns["_remember_mayhem_refusal"](1, self.row["mint"])
        self.assertFalse(self.ns["_entry_scheduler_eligible"](self.row))
        self.assertTrue(self.ns["_entry_scheduler_eligible"](dict(self.row, mint="anotherpump")))
        self.assertTrue(self.ns["_entry_scheduler_eligible"](dict(self.row, telegram_id=2)))

    async def test_cached_unlocked_does_not_consume_task_slot(self):
        checks, skips = [], []
        class Guard:
            def check(self, mint, *, enqueue):
                checks.append((mint, enqueue))
                return "unlocked" if mint == "unlocked" else "unknown"
            def record_entry_skip(self, status):
                skips.append(status)
        self.ns.update({"LP_GUARD": Guard(), "LP_UNLOCKED": "unlocked",
                        "is_pumpfun_mint": lambda mint: mint.endswith("pump")})
        eligible = self.ns["_entry_scheduler_eligible"]
        self.assertFalse(eligible(dict(self.row, mint="unlocked")))
        self.assertTrue(eligible(dict(self.row, mint="unknown")))
        self.assertTrue(eligible(self.row))
        self.assertEqual(checks, [("unlocked", False), ("unknown", False)])
        self.assertEqual(skips, ["unlocked"])

    async def test_reused_confirmed_is_not_new_fill(self):
        calls = []
        async def submit(**kw):
            calls.append(kw)
            return {"status": "confirmed", "reused": True}
        process = self.ns["process_live_entry_candidates"]
        result = await process(unused, submit_order=submit, include_dex=True, prefetched_rows=[self.row])
        self.assertEqual(result["confirmed"], 0)
        self.assertEqual(result["reused_skips"], 1)
        self.assertFalse(self.ns["_entry_scheduler_eligible"](self.row))
        self.assertTrue(self.ns["_entry_scheduler_eligible"](dict(self.row, launch_at="different-cycle")))
        result = await process(unused, submit_order=submit, include_dex=True, prefetched_rows=[self.row])
        self.assertEqual(len(calls), 1)

    async def test_normal_confirmation_not_suppressed(self):
        async def submit(**kw):
            return {"status": "confirmed", "reused": False}
        result = await self.ns["process_live_entry_candidates"](unused, submit_order=submit, include_dex=True, prefetched_rows=[self.row])
        self.assertEqual(result["confirmed"], 1)
        self.assertEqual(result["reused_skips"], 0)

    async def test_profitability_capacity_is_not_an_execution_failure(self):
        async def submit(**kw):
            return {"status":"failed", "errorCode":"live_profitability_lane_capacity"}
        result = await self.ns["process_live_entry_candidates"](unused, submit_order=submit, include_dex=True, prefetched_rows=[self.row])
        self.assertEqual(result["risk_skips"], 1)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(result["confirmed"], 0)

    async def test_health_probe_does_not_cache_open_circuit(self):
        calls = []
        state = {"on": False}
        async def request(*args, **kw):
            calls.append(args)
            return {"checks": {"fill_ledger": True}}
        request.db_available = lambda: state["on"]
        health = self.ns["get_live_database_health"]
        self.assertIsNone(await health(request))
        self.assertEqual(calls, [])
        state["on"] = True
        self.assertEqual((await health(request))["checks"]["fill_ledger"], True)
        self.assertEqual(len(calls), 1)

    async def test_shrine_batch_avoids_fallback_when_circuit_opens(self):
        ns = extract("shrine_trade_feed.py", {"SHRINE_TRADE_BATCH_SIZE", "_shrine_database_available",
            "_shrine_record_db_pause", "persist_shrine_trade_batch", "observe_shrine_timing"},
            {"log": logging.getLogger(__name__)})
        async def request(*args, **kw):
            calls.append(args)
            state["on"] = False
            raise RuntimeError("Supabase timeout backoff active")
        calls, state, stats = [], {"on": False}, {}
        request.db_available = lambda: state["on"]
        events = [{"marketCapSol": 1}, {"marketCapSol": 2}]
        self.assertFalse(await ns["persist_shrine_trade_batch"](events, request, stats))
        self.assertEqual(calls, [])
        state["on"] = True
        self.assertFalse(await ns["persist_shrine_trade_batch"](events, request, stats))
        self.assertEqual(len(calls), 1)
        self.assertEqual(stats.get("shrineTradeBatchFallbacks", 0), 0)
        self.assertEqual(stats["shrineTradeLastError"], "database_paused")


if __name__ == "__main__":
    unittest.main()
