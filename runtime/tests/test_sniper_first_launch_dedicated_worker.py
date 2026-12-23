import asyncio
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from sniper_live_engine import first_launch_event_worker


class FirstLaunchDedicatedWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_event_worker_processes_candidate_without_shared_worker_wake(self):
        mint = "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump"
        event_at = datetime.now(timezone.utc)
        event = {
            "mint": mint,
            "signature": "first-buy-signature",
            "side": "buy",
            "eventAt": int(event_at.timestamp() * 1000),
            "trader": "first-buyer",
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
            "_candidate_feed": "sniper_live_entry_candidates_mux_v2",
        }
        queue = asyncio.Queue()
        queue.put_nowait((event, "shrine", int(event_at.timestamp() * 1000)))
        state = {}
        request = AsyncMock()
        request.db_available = lambda: True
        load_candidates = AsyncMock(side_effect=[[], [candidate]])
        process_candidates = AsyncMock(return_value={
            "checked": 1, "submitted": 1, "confirmed": 0,
            "unknown": 0, "failed": 0, "errors": 0, "sweep_ms": 5,
        })

        with (
            patch("sniper_live_engine.live_execution_ready", return_value=True),
            patch("sniper_live_engine.live_execution_enabled", return_value=True),
            patch("sniper_live_engine.live_buy_enabled", return_value=True),
            patch("sniper_live_engine._live_database_missing_checks", new=AsyncMock(return_value=[])),
            patch("sniper_live_engine._load_live_entry_candidate_rows", new=load_candidates),
            patch("sniper_live_engine._run_priority_live_entry_candidates", new=process_candidates),
        ):
            task = asyncio.create_task(first_launch_event_worker(request, state, queue))
            try:
                await asyncio.wait_for(process_candidates.awaited, timeout=1.5)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        self.assertEqual(load_candidates.await_count, 2)
        self.assertEqual(process_candidates.await_count, 1)
        self.assertEqual(process_candidates.await_args.kwargs["prefetched_rows"], [candidate])
        self.assertEqual(queue.qsize(), 0)
        self.assertEqual(state["firstLaunchWorkerCandidates"], 1)


if __name__ == "__main__":
    unittest.main()
