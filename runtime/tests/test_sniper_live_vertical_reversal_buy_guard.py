import asyncio
import unittest
from unittest.mock import AsyncMock

from sniper_live_engine import _live_vertical_reversal_guard

ZOMBCASH_MINT = "6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump"


class LiveVerticalReversalBuyGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_candidate_is_deferred(self):
        request = AsyncMock(return_value=[{"action": "defer_buy"}])
        self.assertEqual(await _live_vertical_reversal_guard(request, "mint-a"), "defer_buy")
        request.assert_awaited_once_with("POST", "rpc/sniper_live_vertical_reversal_guard", payload={"p_mint": "mint-a"})

    async def test_open_position_wakes_existing_exit_worker(self):
        wake = asyncio.Event()
        request = AsyncMock(return_value={"action": "emergency_exit"})
        self.assertEqual(await _live_vertical_reversal_guard(request, "mint-b", {"_liveExitWakeEvent": wake}), "emergency_exit")
        self.assertTrue(wake.is_set())

    async def test_zombcash_mint_bypasses_new_guard(self):
        request = AsyncMock()
        self.assertEqual(await _live_vertical_reversal_guard(request, ZOMBCASH_MINT), "allow")
        request.assert_not_awaited()

    async def test_unknown_rpc_shape_fails_open_without_false_action(self):
        request = AsyncMock(return_value=None)
        self.assertEqual(await _live_vertical_reversal_guard(request, "mint-c"), "allow")


if __name__ == "__main__":
    unittest.main()
