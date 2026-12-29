"""Offline behavioral regressions for the entry flow recovery."""
import ast
import asyncio
import logging
import inspect
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from sniper_signal_capture import SignalCapturePolicy

ROOT = Path(__file__).resolve().parents[1]


def extract(name, wanted, **injected):
    tree = ast.parse((ROOT / name).read_text())
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in wanted]
    scope = dict(globals(), **injected)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), name, "exec"), scope)
    return scope


class EntryFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_ready_first_launch_does_not_wait_for_slow_mint(self):
        slow_started, release_slow, fast_processed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        fast, slow = "A"*32, "B"*32

        async def rpc(request, event, source, state):
            if event["mint"] == slow:
                slow_started.set()
                await release_slow.wait()
            return [{"mint": event["mint"], "telegram_id": 1}]

        async def process(request, **kwargs):
            if kwargs["prefetched_rows"][0]["mint"] == fast:
                fast_processed.set()
            return {"checked": 1}

        async def database(*args):
            return []

        async def request(*args, **kwargs):
            raise AssertionError("unexpected RPC")

        ns = extract("sniper_live_engine.py", {"first_launch_event_worker", "_first_launch_queue_latency_ms"},
                     live_execution_ready=lambda: True, live_execution_enabled=lambda: True,
                     live_buy_enabled=lambda: True, _live_database_missing_checks=database,
                     LIVE_ENTRY_DATABASE_CHECKS=(), _first_launch_event_rpc=rpc,
                     _candidate_priority_sort_key=lambda row, now: 0,
                     _run_priority_live_entry_candidates=process, log=logging.getLogger(__name__))
        queue = asyncio.Queue()
        now = int(time.time()*1000)
        for mint in [slow, fast]:
            queue.put_nowait(({"mint": mint, "signature": mint, "side": "buy", "eventAt": now-4100},
                              "shrine", now, "shrine"))
        task = asyncio.create_task(ns["first_launch_event_worker"](request, {}, queue))
        try:
            await asyncio.wait_for(slow_started.wait(), 1)
            await asyncio.wait_for(fast_processed.wait(), 1)
            self.assertFalse(release_slow.is_set())
        finally:
            release_slow.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_advisory_risk_refusal_and_unavailable_fallback(self):
        ns = extract("sniper_live_engine.py", {"_profitability_lane_has_capacity"})
        seen = []
        async def deny(method, route, payload):
            seen.append((route, payload))
            return False
        async def unavailable(*args, **kwargs):
            raise RuntimeError("database unavailable")
        check = ns["_profitability_lane_has_capacity"]
        self.assertFalse(await check(deny, 7, {"lane": "prelaunch"}))
        self.assertEqual(seen[0][1], {"p_telegram_id": 7, "p_lane": "prelaunch"})
        self.assertTrue(await check(unavailable, 7, {"lane": "prelaunch"}))
        self.assertTrue(await check(unavailable, 7, None))

    def test_prelaunch_sells_only_for_bounded_registered_mint(self):
        now = [1800000000000]
        mint, creator = "A"*32, "B"*32
        state = {"firstBuyOnlyEnabled": True, "discoverySourceSettings": {"pre_launch_entry": {"enabled": True}}}
        policy = SignalCapturePolicy(state, lambda *a: True, now_ms=lambda: now[0])
        event = {"mint": mint, "trader": creator, "side": "sell", "eventAt": now[0],
                 "signature": "sell", "solAmount": 1, "tokenAmount": 1000, "priceSol": 0.001}
        self.assertFalse(policy.pre_launch_trade_wanted(event, claim=True))
        self.assertTrue(policy.register_pre_launch({"mint": mint, "creator": creator, "eventType": "create",
                                                   "eventAt": now[0], "source": "pumpdev"}))
        self.assertTrue(policy.pre_launch_trade_wanted(event, claim=True))
        self.assertFalse(policy.pre_launch_trade_wanted(event, claim=True))
        self.assertTrue(policy.pre_launch_trade_wanted(event))
        now[0] += 30001
        self.assertFalse(policy.pre_launch_trade_wanted(event))


if __name__ == "__main__":
    unittest.main()
