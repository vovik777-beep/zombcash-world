import asyncio
import unittest
from unittest.mock import AsyncMock

from sniper_live_engine import _live_vertical_reversal_guard, process_live_entry_candidates

ZOMBCASH_MINT = "6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump"


class LiveVerticalReversalBuyGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_candidate_is_deferred(self):
        request = AsyncMock(return_value=[{"action": "defer_buy"}])
        self.assertEqual(await _live_vertical_reversal_guard(request, "mint-a", source_details={"gmgn_signal":{"metrics":{"price_change_5m_pct":417}}}), "defer_buy")
        request.assert_awaited_once_with("POST", "rpc/sniper_live_vertical_reversal_guard", payload={"p_mint": "mint-a", "p_source_details": {"gmgn_signal":{"metrics":{"price_change_5m_pct":417}}}})

    async def test_open_position_wakes_existing_exit_worker(self):
        wake = asyncio.Event()
        request = AsyncMock(return_value={"action": "emergency_exit"})
        self.assertEqual(await _live_vertical_reversal_guard(request, "mint-b", {"_liveExitWakeEvent": wake}), "emergency_exit")
        self.assertTrue(wake.is_set())

    async def test_zombcash_mint_bypasses_new_guard(self):
        request = AsyncMock()
        self.assertEqual(await _live_vertical_reversal_guard(request, ZOMBCASH_MINT), "allow")
        request.assert_not_awaited()

    async def test_unknown_rpc_shape_defers_buy_safely(self):
        request = AsyncMock(return_value=None)
        self.assertEqual(await _live_vertical_reversal_guard(request, "mint-c"), "defer_buy")


    async def test_defer_buy_prevents_submit(self):
        from datetime import datetime, timezone
        request = AsyncMock(return_value={"action": "defer_buy"})
        submit = AsyncMock(return_value={"status": "confirmed"})
        row = {
            "telegram_id": 7, "mint": "examplepump",
            "launch_at": datetime.now(timezone.utc).isoformat(),
            "entry_at": datetime.now(timezone.utc).isoformat(),
            "max_trade_sol": 0.002, "execution_route": "pump",
        }
        result = await process_live_entry_candidates(request, submit_order=submit, prefetched_rows=[row])
        self.assertEqual(result["vertical_deferred"], 1)
        submit.assert_not_awaited()

    async def test_emergency_exit_skips_buy_and_wakes_worker(self):
        from datetime import datetime, timezone
        wake = asyncio.Event()
        request = AsyncMock(return_value={"action": "emergency_exit"})
        submit = AsyncMock(return_value={"status": "confirmed"})
        row = {
            "telegram_id": 7, "mint": "examplepump",
            "launch_at": datetime.now(timezone.utc).isoformat(),
            "entry_at": datetime.now(timezone.utc).isoformat(),
            "max_trade_sol": 0.002, "execution_route": "pump",
        }
        result = await process_live_entry_candidates(
            request, submit_order=submit, prefetched_rows=[row],
            live_state={"_liveExitWakeEvent": wake},
        )
        self.assertEqual(result["vertical_emergency_exit"], 1)
        self.assertTrue(wake.is_set())
        submit.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
