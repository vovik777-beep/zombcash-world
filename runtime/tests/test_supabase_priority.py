import asyncio
import unittest

from supabase_priority import PriorityQueueFull, PriorityRequestGate, priority_context


class PriorityRequestGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_higher_priority_waiter_runs_before_background_fifo(self):
        gate = PriorityRequestGate(1)
        order = []
        await gate.acquire()
        async def waiter(name, priority):
            async with gate.slot(priority):
                order.append(name)
        tasks = [
            asyncio.create_task(waiter("background", "background")),
            asyncio.create_task(waiter("buy", "buy")),
            asyncio.create_task(waiter("sell", "sell")),
            asyncio.create_task(waiter("emergency", "emergency_sell")),
        ]
        while gate.snapshot()["queued"] != 4:
            await asyncio.sleep(0)
        await gate.release()
        await asyncio.gather(*tasks)
        self.assertEqual(order, ["emergency", "sell", "buy", "background"])

    async def test_cancelled_waiter_does_not_consume_capacity(self):
        gate = PriorityRequestGate(1)
        await gate.acquire()
        cancelled = asyncio.create_task(gate.acquire("sell"))
        while gate.snapshot()["queued"] != 1:
            await asyncio.sleep(0)
        cancelled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cancelled
        await gate.release()
        async with gate.slot("buy"):
            self.assertEqual(gate.snapshot()["active"], 1)
        self.assertEqual(gate.snapshot()["active"], 0)

    async def test_priority_context_is_inherited_by_gate_acquire(self):
        gate = PriorityRequestGate(1)
        order = []
        await gate.acquire()
        async def waiter(name, priority):
            async with priority_context(priority):
                async with gate.slot():
                    order.append(name)
        low = asyncio.create_task(waiter("background", "background"))
        high = asyncio.create_task(waiter("sell", "sell"))
        while gate.snapshot()["queued"] != 2:
            await asyncio.sleep(0)
        await gate.release()
        await asyncio.gather(low, high)
        self.assertEqual(order, ["sell", "background"])

    async def test_reserved_waiter_capacity_keeps_room_for_sell(self):
        gate = PriorityRequestGate(1, max_waiters=2, reserved_waiters=1)
        await gate.acquire("background")
        background = asyncio.create_task(gate.acquire("background"))
        while gate.snapshot()["queued"] != 1:
            await asyncio.sleep(0)

        with self.assertRaises(PriorityQueueFull):
            await gate.acquire("buy")

        sell = asyncio.create_task(gate.acquire("sell"))
        while gate.snapshot()["queued"] != 2:
            await asyncio.sleep(0)
        await gate.release()
        await sell
        await gate.release()
        await background
        await gate.release()

        snapshot = gate.snapshot()
        self.assertEqual(snapshot["rejected"], 1)
        self.assertEqual(snapshot["queued"], 0)
        self.assertEqual(snapshot["active"], 0)

    async def test_emergency_sell_preempts_low_priority_waiter_at_hard_limit(self):
        gate = PriorityRequestGate(1, max_waiters=2, reserved_waiters=0)
        await gate.acquire("background")
        background = asyncio.create_task(gate.acquire("background"))
        buy = asyncio.create_task(gate.acquire("buy"))
        while gate.snapshot()["queued"] != 2:
            await asyncio.sleep(0)

        emergency = asyncio.create_task(gate.acquire("emergency_sell"))
        while gate.snapshot()["preempted"] != 1:
            await asyncio.sleep(0)
        with self.assertRaises(PriorityQueueFull):
            await background

        await gate.release()
        await emergency
        await gate.release()
        await buy
        await gate.release()

        snapshot = gate.snapshot()
        self.assertEqual(snapshot["preempted"], 1)
        self.assertEqual(snapshot["queued"], 0)
        self.assertEqual(snapshot["active"], 0)

    async def test_full_critical_queue_does_not_evict_another_sell(self):
        gate = PriorityRequestGate(1, max_waiters=1, reserved_waiters=0)
        await gate.acquire("sell")
        emergency = asyncio.create_task(gate.acquire("emergency_sell"))
        while gate.snapshot()["queued"] != 1:
            await asyncio.sleep(0)

        with self.assertRaises(PriorityQueueFull):
            await gate.acquire("sell")

        await gate.release()
        await emergency
        await gate.release()
        self.assertEqual(gate.snapshot()["queued"], 0)


if __name__ == "__main__":
    unittest.main()
