import asyncio
import unittest
from types import SimpleNamespace

from pre_launch_shredstream import pump_curve_execution_ready

from pre_launch_entry import (
    PreLaunchCreate,
    build_source_attribution,
    parse_pre_launch_create,
    pre_launch_enabled,
    pre_launch_event_is_fresh,
    pre_launch_supabase_request,
    technical_execution_ready,
)


def event(kind="PumpFunCreate", mint="Mint111", signature="sig-create", slot=123,
          bonding_curve="Curve111", creator="Creator111"):
    metadata = SimpleNamespace(signature=signature, slot=slot)
    data = SimpleNamespace(metadata=metadata, mint=mint,
                           bonding_curve=bonding_curve, creator=creator)
    return SimpleNamespace(type=SimpleNamespace(value=kind), data=data)


class PreLaunchEntryTests(unittest.TestCase):
    def test_received_at_freshness_uses_15s_age_and_10s_future_skew(self):
        now_ms = 1_800_000_000_000
        self.assertTrue(pre_launch_event_is_fresh(now_ms, now_ms=now_ms))
        self.assertTrue(pre_launch_event_is_fresh(now_ms - 15_000, now_ms=now_ms))
        self.assertFalse(pre_launch_event_is_fresh(now_ms - 15_001, now_ms=now_ms))
        self.assertTrue(pre_launch_event_is_fresh(now_ms + 10_000, now_ms=now_ms))
        self.assertFalse(pre_launch_event_is_fresh(now_ms + 10_001, now_ms=now_ms))
        self.assertFalse(pre_launch_event_is_fresh(None, now_ms=now_ms))
        self.assertFalse(pre_launch_event_is_fresh(True, now_ms=now_ms))

    def test_supabase_adapter_serializes_pre_launch_calls_and_preserves_health(self):
        async def run():
            active = 0
            maximum = 0

            async def request(method, path, payload=None):
                nonlocal active, maximum
                active += 1
                maximum = max(maximum, active)
                await asyncio.sleep(0.01)
                active -= 1
                return path

            request.db_available = lambda: True
            wrapped = pre_launch_supabase_request(request)
            results = await asyncio.gather(*[
                wrapped("POST", f"rpc/prelaunch_{index}") for index in range(4)
            ])
            self.assertEqual(maximum, 1)
            self.assertEqual(len(results), 4)
            self.assertTrue(wrapped.db_available())
            self.assertIs(pre_launch_supabase_request(wrapped), wrapped)

        asyncio.run(run())

    def test_pre_launch_buy_db_lane_bypasses_background_confirmation_lane(self):
        async def run():
            from supabase_priority import _current_priority
            background_entered = asyncio.Event()
            release_background = asyncio.Event()

            async def request(method, path, payload=None):
                if path == "background":
                    background_entered.set()
                    await release_background.wait()
                return _current_priority.get()

            background = pre_launch_supabase_request(request, priority="background")
            buy = pre_launch_supabase_request(request, priority="buy")
            background_task = asyncio.create_task(background("POST", "background"))
            await asyncio.wait_for(background_entered.wait(), 0.1)
            buy_priority = await asyncio.wait_for(buy("POST", "buy"), 0.1)
            release_background.set()
            background_priority = await background_task
            self.assertEqual(buy_priority, "buy")
            self.assertEqual(background_priority, "background")

        asyncio.run(run())

    def test_global_sell_priorities_remain_ahead_of_pre_launch_buy(self):
        async def run():
            from supabase_priority import PriorityRequestGate, _current_priority

            gate = PriorityRequestGate(1)
            background_entered = asyncio.Event()
            release_background = asyncio.Event()
            order = []

            async def base_request(method, path, payload=None):
                async with gate.acquire():
                    order.append(path)
                    if path == "background":
                        background_entered.set()
                        await release_background.wait()
                    return path

            background = pre_launch_supabase_request(base_request, priority="background")
            buy = pre_launch_supabase_request(base_request, priority="buy")

            async def prioritized(path, priority):
                token = _current_priority.set(priority)
                try:
                    return await base_request("POST", path)
                finally:
                    _current_priority.reset(token)

            background_task = asyncio.create_task(background("POST", "background"))
            await asyncio.wait_for(background_entered.wait(), 0.1)
            buy_task = asyncio.create_task(buy("POST", "buy"))
            sell_task = asyncio.create_task(prioritized("sell", "sell"))
            emergency_task = asyncio.create_task(prioritized("emergency", "emergency_sell"))

            for _ in range(50):
                if gate.snapshot()["waiting"] == 3:
                    break
                await asyncio.sleep(0.002)
            self.assertEqual(gate.snapshot()["waiting"], 3)
            release_background.set()
            await asyncio.gather(background_task, buy_task, sell_task, emergency_task)
            self.assertEqual(order, ["background", "emergency", "sell", "buy"])

        asyncio.run(run())

    def test_pre_launch_supabase_gate_does_not_block_sell_request(self):
        async def run():
            entered = asyncio.Event()
            release = asyncio.Event()

            async def request(method, path, payload=None):
                if path == "prelaunch":
                    entered.set()
                    await release.wait()
                return path

            wrapped = pre_launch_supabase_request(request)
            pre_launch_task = asyncio.create_task(wrapped("POST", "prelaunch"))
            await asyncio.wait_for(entered.wait(), 0.1)
            sell_result = await asyncio.wait_for(request("POST", "sell"), 0.1)
            release.set()
            self.assertEqual(sell_result, "sell")
            self.assertEqual(await pre_launch_task, "prelaunch")

        asyncio.run(run())

    def test_supabase_adapter_bounds_call_duration_and_releases_slot(self):
        from unittest.mock import patch
        from pre_launch_metrics import snapshot as metrics_snapshot
        import pre_launch_entry as policy

        before = metrics_snapshot()

        async def run():
            calls = 0

            async def request(method, path, payload=None):
                nonlocal calls
                calls += 1
                if calls == 1:
                    await asyncio.sleep(0.1)
                return "ok"

            wrapped = pre_launch_supabase_request(request)
            with patch.object(policy, "PRE_LAUNCH_SUPABASE_CALL_TIMEOUT_SECONDS", 0.001):
                with self.assertRaisesRegex(RuntimeError, "pre_launch_supabase_timeout"):
                    await wrapped("POST", "rpc/slow")
                self.assertEqual(await wrapped("POST", "rpc/recovered"), "ok")
            self.assertEqual(calls, 2)

        asyncio.run(run())
        after = metrics_snapshot()
        self.assertEqual(after["counters"].get("db_timeouts", 0) - before["counters"].get("db_timeouts", 0), 1)
        self.assertEqual(after["counters"].get("db_success", 0) - before["counters"].get("db_success", 0), 1)
        self.assertGreaterEqual(after["latency_ms"]["db_request"]["count"], 2)

    def test_supabase_adapter_fails_fast_when_pre_launch_slot_is_busy(self):
        from unittest.mock import patch
        import pre_launch_entry as policy

        async def run():
            async def request(method, path, payload=None):
                return True

            wrapped = pre_launch_supabase_request(request)
            loop = asyncio.get_running_loop()
            gate = policy._PRE_LAUNCH_SUPABASE_GATES[loop]["background"]
            await gate.acquire()
            try:
                with patch.object(policy, "PRE_LAUNCH_SUPABASE_ADMISSION_TIMEOUT_SECONDS", 0.001):
                    with self.assertRaisesRegex(RuntimeError, "pre_launch_supabase_budget_busy"):
                        await wrapped("POST", "rpc/prelaunch_busy")
            finally:
                gate.release()

        asyncio.run(run())

    def test_switch_is_fail_closed(self):
        self.assertFalse(pre_launch_enabled({}))
        self.assertFalse(pre_launch_enabled({"pre_launch_entry": {"enabled": 1}}))
        self.assertTrue(pre_launch_enabled({"pre_launch_entry": {"enabled": True}}))
        self.assertFalse(pre_launch_enabled({"pre_launch_entry": {"enabled": False}}))

    def test_accepts_create_and_create_v2_only(self):
        self.assertEqual(parse_pre_launch_create(event()).creation_slot, 123)
        self.assertEqual(parse_pre_launch_create(event("PumpFunCreateV2")).mint, "Mint111")
        self.assertIsNone(parse_pre_launch_create(event("PumpFunBuy")))

    def test_rejects_missing_chain_identity(self):
        self.assertIsNone(parse_pre_launch_create(event(signature="")))
        self.assertIsNone(parse_pre_launch_create(event(slot=0)))
        self.assertIsNone(parse_pre_launch_create(event(mint="")))

    def test_no_token_quality_filters(self):
        self.assertTrue(technical_execution_ready(
            mint="Mint111", bonding_curve="Curve111", route_ready=True,
            quote_fresh=True, wallet_ready=True, live_armed=True,
            order_state_clear=True,
        ))

    def test_every_technical_gate_is_required(self):
        base = dict(mint="Mint111", bonding_curve="Curve111", route_ready=True,
                    quote_fresh=True, wallet_ready=True, live_armed=True,
                    order_state_clear=True)
        for key in base:
            candidate = dict(base)
            candidate[key] = False if isinstance(candidate[key], bool) else ""
            self.assertFalse(technical_execution_ready(**candidate), key)

    def test_curve_readiness_is_technical_and_fail_closed(self):
        ready = {
            "address": "Curve111",
            "complete": False,
            "real_token_reserves": 10,
            "real_quote_reserves": 20,
        }
        self.assertTrue(pump_curve_execution_ready(ready, "Curve111"))
        self.assertFalse(pump_curve_execution_ready(ready, "DifferentCurve"))
        self.assertFalse(pump_curve_execution_ready({**ready, "complete": True}, "Curve111"))
        self.assertFalse(pump_curve_execution_ready({**ready, "real_token_reserves": 0}, "Curve111"))
        self.assertFalse(pump_curve_execution_ready({**ready, "real_quote_reserves": 0}, "Curve111"))
        self.assertFalse(pump_curve_execution_ready(None, "Curve111"))

    def test_attribution_carries_creation_identity_and_unknown_block0_cost(self):
        create = parse_pre_launch_create(event())
        attr = build_source_attribution(create, event_source="shredstream")
        self.assertEqual(attr["strategy"], "pre_launch_entry")
        self.assertEqual(attr["creation_slot"], 123)
        self.assertEqual(attr["creation_signature"], "sig-create")
        self.assertEqual(attr["event_type"], "CREATE")
        self.assertEqual(attr["event_source"], "shredstream")
        self.assertIsNone(attr["block0_applicable"])
        self.assertIsNone(attr["block0_fee_sol"])
        self.assertEqual(attr["block0_fee_status"], "awaiting_confirmed_transaction")


if __name__ == "__main__":
    unittest.main()
