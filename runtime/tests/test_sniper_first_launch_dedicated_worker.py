import asyncio
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from sniper_live_engine import first_launch_event_worker, _first_launch_event_rpc, _first_launch_queue_latency_ms


class FirstLaunchDedicatedWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_event_worker_uses_direct_rpc_without_shared_mux(self):
        mint = "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump"
        event_at = datetime.now(timezone.utc)
        event = {
            "mint": mint,
            "signature": "first-buy-signature",
            "side": "buy",
            "eventAt": int(event_at.timestamp() * 1000) - 4000,
            "trader": "first-buyer",
            "solAmount": 0.05,
            "tokenAmount": 100000,
            "priceSol": 0.0000005,
        }
        candidate = {
            "telegram_id": 7,
            "mint": mint,
            "launch_at": event_at.isoformat(),
            "entry_at": event_at.isoformat(),
            "entry_trader": "first-buyer",
            "max_trade_sol": 0.002,
            "max_slippage_bps": 500,
            "execution_route": "pump",
        }
        queue = asyncio.Queue()
        queue.put_nowait((event, "shrine", int(event_at.timestamp() * 1000), "pumpdev"))
        state = {}
        request = AsyncMock()
        request.db_available = lambda: True
        request.return_value = [candidate]
        priorities = []

        @asynccontextmanager
        async def priority_context(name):
            priorities.append(name)
            yield

        request.priority_context = priority_context
        processed = asyncio.Event()
        processed_rows = []

        async def process_candidates(*args, **kwargs):
            processed_rows.extend(kwargs.get("prefetched_rows") or [])
            processed.set()
            return {
                "checked": 1, "submitted": 1, "confirmed": 0,
                "unknown": 0, "failed": 0, "errors": 0, "sweep_ms": 5,
            }

        with (
            patch("sniper_live_engine.live_execution_ready", return_value=True),
            patch("sniper_live_engine.live_execution_enabled", return_value=True),
            patch("sniper_live_engine.live_buy_enabled", return_value=True),
            patch("sniper_live_engine._live_database_missing_checks", new=AsyncMock(return_value=[])),
            patch("sniper_live_engine._run_priority_live_entry_candidates", new=process_candidates),
        ):
            task = asyncio.create_task(first_launch_event_worker(request, state, queue))
            try:
                await asyncio.wait_for(processed.wait(), timeout=1.5)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        request.assert_awaited_once()
        args, kwargs = request.await_args
        self.assertEqual(args[1], "rpc/sniper_first_launch_event_candidates")
        self.assertEqual(kwargs["payload"]["p_source"], "shrine")
        self.assertEqual(priorities, ["buy", "buy"])
        self.assertEqual(processed_rows[0]["source_keys"], ["launch:pumpdev", "trade:shrine"])
        self.assertEqual(
            processed_rows[0]["source_details"]["first_launch_event"]["launch_source"],
            "pumpdev",
        )
        self.assertEqual(
            processed_rows[0]["source_details"]["first_launch_event"]["trade_source"],
            "shrine",
        )
        self.assertEqual(queue.qsize(), 0)
        self.assertEqual(state["firstLaunchWorkerCandidates"], 1)
        self.assertEqual(state["firstLaunchWorkerEvents"], 1)
        self.assertEqual(state["firstLaunchWorkerNoCandidate"], 0)
        self.assertIsNotNone(state["firstLaunchWorkerLastQueueToCandidateMs"])
        self.assertEqual(state["firstLaunchEntryQueueDepth"], 0)
        self.assertEqual(state["firstLaunchWorkerBuyChecked"], 1)
        self.assertEqual(state["firstLaunchWorkerBuyOrdersAttempted"], 1)
        self.assertEqual(state["firstLaunchWorkerBuySubmitted"], 1)
        self.assertEqual(state["firstLaunchWorkerBuyConfirmed"], 0)


    async def test_worker_rechecks_after_each_distinct_buy_in_the_window(self):
        mint = "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump"
        now = int(datetime.now(timezone.utc).timestamp() * 1000) - 4000
        first = {"mint": mint, "signature": "buy-1", "side": "buy", "eventAt": now,
                 "trader": "C" * 32, "solAmount": 0.01, "tokenAmount": 1000, "priceSol": 0.00001}
        second = dict(first, signature="buy-2", solAmount=0.01, eventAt=now + 500)
        candidate = {
            "telegram_id": 7, "mint": mint, "launch_at": datetime.now(timezone.utc).isoformat(),
            "entry_at": datetime.now(timezone.utc).isoformat(), "entry_trader": "C" * 32,
            "max_trade_sol": 0.002, "max_slippage_bps": 500, "execution_route": "pump",
        }
        queue = asyncio.Queue()
        queue.put_nowait((first, "shrine", now, "pumpdev"))
        queue.put_nowait((second, "shrine", now + 500, "pumpdev"))
        state = {}
        request = AsyncMock(return_value=[candidate])
        request.db_available = lambda: True
        processed = asyncio.Event()
        processed_rows = []

        async def process_candidates(*args, **kwargs):
            processed_rows.extend(kwargs.get("prefetched_rows") or [])
            processed.set()
            return {"checked": 1, "submitted": 0, "confirmed": 0,
                    "unknown": 0, "failed": 0, "errors": 0, "sweep_ms": 1}

        with (
            patch("sniper_live_engine.live_execution_ready", return_value=True),
            patch("sniper_live_engine.live_execution_enabled", return_value=True),
            patch("sniper_live_engine.live_buy_enabled", return_value=True),
            patch("sniper_live_engine._live_database_missing_checks", new=AsyncMock(return_value=[])),
            patch("sniper_live_engine._run_priority_live_entry_candidates", new=process_candidates),
        ):
            task = asyncio.create_task(first_launch_event_worker(request, state, queue))
            try:
                await asyncio.wait_for(processed.wait(), timeout=1.5)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        self.assertEqual(request.await_count, 1)
        self.assertEqual(state["firstLaunchWorkerEvents"], 2)
        self.assertEqual(state["firstLaunchWorkerNoCandidate"], 0)
        self.assertEqual(len(processed_rows), 1)
        self.assertEqual(processed_rows[0]["mint"], mint)

    async def test_earlier_mint_does_not_wait_for_later_mints_window(self):
        mint_a = "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump"
        mint_b = "7P7F9USPQ332N7QZBs6bwNXsL4AB6riEJtGv5Rxtpump"
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        event_a = {
            "mint": mint_a, "signature": "buy-a", "side": "buy",
            "eventAt": now_ms - 4000, "trader": "A" * 32,
            "solAmount": 0.05, "tokenAmount": 100000, "priceSol": 0.0000005,
        }
        event_b = {
            "mint": mint_b, "signature": "buy-b", "side": "buy",
            "eventAt": now_ms - 1000, "trader": "B" * 32,
            "solAmount": 0.05, "tokenAmount": 100000, "priceSol": 0.0000005,
        }
        candidate_a = {
            "telegram_id": 7, "mint": mint_a,
            "launch_at": datetime.now(timezone.utc).isoformat(),
            "entry_at": datetime.now(timezone.utc).isoformat(),
            "max_trade_sol": 0.002, "max_slippage_bps": 500,
            "execution_route": "pump",
        }
        queue = asyncio.Queue()
        queue.put_nowait((event_a, "shrine", now_ms, "pumpdev"))
        queue.put_nowait((event_b, "shrine", now_ms, "pumpdev"))
        request = AsyncMock()
        request.db_available = lambda: True
        request.priority_context = None
        state = {}
        processed_a = asyncio.Event()

        async def event_rpc(_request, event, _source, _state):
            return [candidate_a] if event["mint"] == mint_a else []

        async def process_candidates(*_args, **kwargs):
            rows = kwargs.get("prefetched_rows") or []
            if rows and rows[0].get("mint") == mint_a:
                processed_a.set()
            return {"checked": 1, "submitted": 0, "confirmed": 0,
                    "unknown": 0, "failed": 0, "errors": 0, "sweep_ms": 1}

        with (
            patch("sniper_live_engine.live_execution_ready", return_value=True),
            patch("sniper_live_engine.live_execution_enabled", return_value=True),
            patch("sniper_live_engine.live_buy_enabled", return_value=True),
            patch("sniper_live_engine._live_database_missing_checks", new=AsyncMock(return_value=[])),
            patch("sniper_live_engine._first_launch_event_rpc", new=event_rpc),
            patch("sniper_live_engine._run_priority_live_entry_candidates", new=process_candidates),
        ):
            task = asyncio.create_task(first_launch_event_worker(request, state, queue))
            try:
                await asyncio.wait_for(processed_a.wait(), timeout=1.5)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

    async def test_first_launch_queue_latency_uses_enqueue_timestamp(self):
        self.assertEqual(_first_launch_queue_latency_ms(1000, now_ms=1375), 375)
        self.assertEqual(_first_launch_queue_latency_ms(1500, now_ms=1375), 0)
        self.assertIsNone(_first_launch_queue_latency_ms(None, now_ms=1375))

    async def test_first_launch_rpc_retries_one_database_deadlock(self):
        request = AsyncMock(side_effect=[
            RuntimeError("first_launch_rpc_retryable_deadlock"),
            [{"mint": "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump"}],
        ])
        state = {}
        payload = {
            "mint": "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump",
            "signature": "idempotent-signature",
            "side": "buy",
        }

        rows = await _first_launch_event_rpc(request, payload, "shrine", state)

        self.assertEqual(len(rows), 1)
        self.assertEqual(request.await_count, 2)
        self.assertEqual(state["firstLaunchWorkerDeadlockRetries"], 1)

    async def test_first_launch_rpc_uses_buy_priority(self):
        request = AsyncMock(return_value=[])
        priorities = []

        @asynccontextmanager
        async def priority_context(name):
            priorities.append(name)
            yield

        request.priority_context = priority_context
        await _first_launch_event_rpc(request, {"side": "buy"}, "shrine", {})

        self.assertEqual(priorities, ["buy"])
        self.assertEqual(request.await_count, 1)

    async def test_first_launch_rpc_does_not_retry_validation_errors(self):
        request = AsyncMock(side_effect=RuntimeError("invalid_first_launch_trade_event"))
        with self.assertRaisesRegex(RuntimeError, "invalid_first_launch_trade_event"):
            await _first_launch_event_rpc(request, {"side": "buy"}, "shrine", {})
        self.assertEqual(request.await_count, 1)


if __name__ == "__main__":
    unittest.main()
