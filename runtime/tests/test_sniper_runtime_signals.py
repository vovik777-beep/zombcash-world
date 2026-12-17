import asyncio
import unittest
from unittest.mock import AsyncMock

from sniper_runtime_signals import (
    ENTRY_MIN_WAIT_SECONDS,
    ENTRY_POLL_SECONDS,
    entry_signalling_request,
    select_trade_feed_provider,
    wait_for_entry_poll,
)


class EntrySignalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.signal = asyncio.Event()
        self.enabled = asyncio.Event()
        self.enabled.set()
        self.state = {}
        self.upsert = "rpc/sniper_trade_upsert"

    async def test_signal_only_after_committed_buy(self):
        pending = asyncio.Event()
        release = asyncio.Event()
        response = {"side": "buy", "signature": "example"}
        async def persist(method, path, **kwargs):
            pending.set()
            await release.wait()
            return response
        request = entry_signalling_request(persist, self.signal, self.enabled, self.state)
        task = asyncio.create_task(request("POST", self.upsert, payload={}))
        await pending.wait()
        self.assertFalse(self.signal.is_set())
        release.set()
        self.assertIs(await task, response)
        self.assertTrue(self.signal.is_set())
        self.assertEqual(self.state["liveEntrySignalCount"], 1)

    async def test_ignored_duplicates_sells_and_failed_writes_do_not_signal(self):
        for result in (
            {"side": "sell", "signature": "x"},
            {"side": "buy", "signature": "x", "duplicate": True},
            {"side": "buy", "signature": "x", "ignored": True},
            {"side": "buy"}, None, [],
        ):
            with self.subTest(result=result):
                request = entry_signalling_request(AsyncMock(return_value=result), self.signal, self.enabled, self.state)
                self.assertIs(await request("POST", self.upsert, payload={}), result)
                self.assertFalse(self.signal.is_set())
        request = entry_signalling_request(AsyncMock(side_effect=RuntimeError("DB unavailable")), self.signal, self.enabled, self.state)
        with self.assertRaises(RuntimeError):
            await request("POST", self.upsert, payload={})
        self.assertFalse(self.signal.is_set())

    async def test_opt_out_and_unrelated_requests_do_not_signal(self):
        mock = AsyncMock(return_value={"side": "buy", "signature": "x"})
        request = entry_signalling_request(mock, self.signal, self.enabled, self.state)
        await request("POST", "rpc/other", payload={}, params={"limit": 1})
        mock.assert_awaited_once_with("POST", "rpc/other", payload={}, params={"limit": 1})
        self.assertFalse(self.signal.is_set())
        self.enabled.clear()
        await request("POST", self.upsert, payload={})
        self.assertFalse(self.signal.is_set())

    async def test_poll_is_bounded_and_signal_wakes_early(self):
        loop = asyncio.get_running_loop()
        self.signal.set()
        start = loop.time()
        self.assertEqual(await wait_for_entry_poll(self.signal, min_wait=0.02, interval=0.25), "trade")
        self.assertGreaterEqual(loop.time() - start, 0.02)
        self.assertLess(loop.time() - start, 0.25)
        self.assertTrue(self.signal.is_set())  # only clear at next sweep start
        self.assertEqual(ENTRY_MIN_WAIT_SECONDS, 0.5)
        self.assertEqual(ENTRY_POLL_SECONDS, 1.0)

    async def test_fallback_poll_and_cancellation(self):
        self.assertEqual(await wait_for_entry_poll(self.signal, min_wait=0.005, interval=0.02), "poll")
        task = asyncio.create_task(wait_for_entry_poll(self.signal, min_wait=0.005, interval=10))
        await asyncio.sleep(0.02)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task


class TradeProviderSelectionTests(unittest.TestCase):
    def test_primary_fallback_and_return(self):
        self.assertEqual(select_trade_feed_provider("h", "q", 0, 1), "helius")
        self.assertEqual(select_trade_feed_provider("h", "q", 60, 30), "quicknode")
        self.assertEqual(select_trade_feed_provider("h", "q", 60, 60), "helius")

    def test_missing_primary_and_no_fallback_during_cooldown(self):
        self.assertEqual(select_trade_feed_provider(None, "q", 0, 1), "quicknode")
        self.assertIsNone(select_trade_feed_provider("h", None, 60, 30))
        self.assertIsNone(select_trade_feed_provider(None, None, 0, 1))
        self.assertEqual(select_trade_feed_provider("h", None, 60, 61), "helius")
