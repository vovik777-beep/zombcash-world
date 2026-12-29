import asyncio
import unittest

from supabase_priority import PriorityRequestGate, priority_context


class PriorityRequestGateTests(unittest.IsolatedAsyncioTestCase):

    async def test_three_requests_can_run_concurrently(self):
        gate = PriorityRequestGate(3)
        entered = asyncio.Event()
        release = asyncio.Event()
        active = 0
        peak = 0

        async def worker():
            nonlocal active, peak
            async with gate.slot("background"):
                active += 1
                peak = max(peak, active)
                if active == 3:
                    entered.set()
                await release.wait()
                active -= 1

        tasks = [asyncio.create_task(worker()) for _ in range(3)]
        await asyncio.wait_for(entered.wait(), timeout=1)
        self.assertEqual(gate.snapshot()["active"], 3)
        self.assertEqual(gate.snapshot()["queued"], 0)
        release.set()
        await asyncio.gather(*tasks)
        self.assertEqual(peak, 3)
        self.assertEqual(gate.snapshot()["active"], 0)

    async def test_sell_uses_reserved_lane_when_background_capacity_is_full(self):
        gate = PriorityRequestGate(3, reserved_sell_capacity=1)
        release = asyncio.Event()
        background_started = 0
        sell_started = asyncio.Event()

        async def background_worker():
            nonlocal background_started
            async with gate.slot("background"):
                background_started += 1
                await release.wait()

        async def sell_worker():
            async with gate.slot("sell"):
                sell_started.set()
                await release.wait()

        background_tasks = [asyncio.create_task(background_worker()) for _ in range(3)]
        for _ in range(100):
            if gate.snapshot()["active"] == 2 and gate.snapshot()["queued"] == 1:
                break
            await asyncio.sleep(0)
        self.assertEqual(gate.snapshot()["active"], 2)
        self.assertEqual(gate.snapshot()["queued"], 1)
        sell_task = asyncio.create_task(sell_worker())
        await asyncio.wait_for(sell_started.wait(), timeout=1)
        self.assertEqual(background_started, 2)
        self.assertEqual(gate.snapshot()["active"], 3)
        self.assertEqual(gate.snapshot()["activeByPriority"], {"background": 2, "sell": 1})
        release.set()
        await asyncio.gather(*background_tasks, sell_task)
        self.assertEqual(gate.snapshot()["active"], 0)

    async def test_sell_and_exact_combo_buy_priorities_precede_regular_and_low_buy(self):
        gate = PriorityRequestGate(1)
        order = []
        await gate.acquire()
        async def waiter(name, priority):
            async with gate.slot(priority):
                order.append(name)
        tasks = [
            asyncio.create_task(waiter("background", "background")),
            asyncio.create_task(waiter("buy_low", "buy_low")),
            asyncio.create_task(waiter("buy", "buy")),
            asyncio.create_task(waiter("buy_top", "buy_top")),
            asyncio.create_task(waiter("sell", "sell")),
            asyncio.create_task(waiter("emergency", "emergency_sell")),
        ]
        while gate.snapshot()["queued"] != 6:
            await asyncio.sleep(0)
        await gate.release()
        await asyncio.gather(*tasks)
        self.assertEqual(
            order,
            ["emergency", "sell", "buy_top", "buy", "buy_low", "background"],
        )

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


if __name__ == "__main__":
    unittest.main()
