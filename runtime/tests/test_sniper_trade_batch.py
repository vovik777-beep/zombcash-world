import asyncio
import unittest
from unittest.mock import patch

from sniper_trade_batch import TradeBatchWriter, RPC


def event(i, source="pumpdev"):
    return {"signature": str(i), "side": "buy", "source": source}


class TradeBatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_burst_is_ordered_bounded_and_counts_committed_results(self):
        calls = []
        state = {}

        async def request(method, path, payload):
            self.assertEqual(path, RPC)
            events = payload["p_events"]
            calls.append([e["signature"] for e in events])
            return {"results": [
                {"duplicate": True} if e["signature"] == "2" else
                {"ignored": True} if e["signature"] == "3" else
                {"error": True, "code": "invalid"} if e["signature"] == "4" else
                {"signature": e["signature"], "side": "buy"} for e in events
            ]}

        writer = TradeBatchWriter(request, state, batch_size=4, flush_seconds=.001)
        task = asyncio.create_task(writer.run())
        for i in range(11):
            await writer.enqueue(event(i, "helius_standard_ws" if i == 3 else "pumpdev"))
        await writer.stop(task)
        self.assertEqual(calls, [["0", "1", "2", "3"], ["4", "5", "6", "7"], ["8", "9", "10"]])
        self.assertEqual(state["tradesReceived"], 8)
        self.assertEqual(state["heliusTradesSkipped"], 1)
        self.assertEqual(state["pumpdevTradePersistErrors"], 1)
        self.assertEqual(writer.metrics["pending"], 0)
        self.assertEqual(writer.metrics["batchesCommitted"], 3)

    async def test_timeout_replays_exact_batch_and_duplicate_does_not_count_as_new(self):
        calls = []
        state = {}

        async def request(method, path, payload):
            calls.append(payload["p_events"])
            if len(calls) == 1:
                raise TimeoutError("possibly committed")
            return {"results": [{"duplicate": True} for _ in payload["p_events"]]}

        writer = TradeBatchWriter(request, state, batch_size=2)
        task = asyncio.create_task(writer.run())
        await writer.enqueue(event(1))
        await writer.enqueue(event(2))
        with patch("sniper_trade_batch.asyncio.sleep", new=unittest.mock.AsyncMock()):
            await writer.stop(task)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(writer.metrics["retries"], 1)
        self.assertEqual(writer.metrics["duplicates"], 2)
        self.assertEqual(writer.metrics["inserted"], 0)
        self.assertEqual(writer.metrics["unconfirmed"], 0)

    async def test_full_queue_blocks_until_worker_can_accept(self):
        gate = asyncio.Event()

        async def request(method, path, payload):
            await gate.wait()
            return {"results": [{"signature": e["signature"], "side": "buy"}
                                for e in payload["p_events"]]}

        writer = TradeBatchWriter(request, {}, batch_size=1, queue_size=1)
        task = asyncio.create_task(writer.run())
        await writer.enqueue(event(1))
        await asyncio.sleep(0)
        await writer.enqueue(event(2))
        third = asyncio.create_task(writer.enqueue(event(3)))
        await asyncio.sleep(0)
        self.assertFalse(third.done())
        gate.set()
        await asyncio.wait_for(third, 1)
        await writer.stop(task)
        self.assertEqual(writer.metrics["inserted"], 3)

    async def test_unavailable_probe_does_not_enable_batch(self):
        async def request(method, path, payload):
            self.assertEqual(payload, {"p_events": []})
            return None
        self.assertFalse(await TradeBatchWriter.supported(request))
