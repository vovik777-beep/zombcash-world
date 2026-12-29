import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

from sniper_live_engine import pre_launch_entry_worker
from sniper_discovery_feed import (
    _queue_discovery_subscriptions, _DISCOVERY_SUBSCRIPTION_UNTIL,
    _GMGN_SUBSCRIPTION_TIMES, _OTHER_SUBSCRIPTION_TIMES, discovery_source_enabled,
)
from sniper_signal_capture import SignalCapturePolicy

MINTS = [ch * 32 for ch in "ABCDEFGHJKLMNPQRSTUVWXYZ"]


class BoundedDiscoveryTests(unittest.TestCase):
    def setUp(self):
        _DISCOVERY_SUBSCRIPTION_UNTIL.clear()
        _GMGN_SUBSCRIPTION_TIMES.clear()
        _OTHER_SUBSCRIPTION_TIMES.clear()

    tearDown = setUp

    def test_signal_only_mode_registers_only_four_admitted_dex_targets(self):
        state = {"firstBuyOnlyEnabled": True, "dexLiveCaptureEnabled": True}
        policy = SignalCapturePolicy(state, discovery_source_enabled)
        queues = [asyncio.Queue(maxsize=40)]
        rows = [{"mint": MINTS[0], "source_key":"gmgn_cto"}]
        rows += [{"mint": m, "source_key":"dexscreener_active"} for m in MINTS[1:8]]
        self.assertEqual(_queue_discovery_subscriptions(rows, queues, state, 1, capture_policy=policy), 4)
        self.assertEqual(queues[0].qsize(), 4)
        self.assertFalse(policy.raw_wanted(MINTS[0]))
        self.assertTrue(policy.raw_wanted(MINTS[1]))
        state["dexLiveCaptureEnabled"] = False
        self.assertFalse(policy.raw_wanted(MINTS[1]))
        self.assertEqual(_queue_discovery_subscriptions(rows, queues, state, 1, capture_policy=policy), 0)

    def test_dex_budget_is_shared_and_observations_do_not_extend_window(self):
        now = [1000000]
        state = {"firstBuyOnlyEnabled": True, "dexLiveCaptureEnabled": True}
        policy = SignalCapturePolicy(state, discovery_source_enabled, now_ms=lambda: now[0])
        for mint in MINTS[:12]:
            self.assertTrue(policy.add_dex(mint))
        self.assertFalse(policy.add_dex(MINTS[12], "geckoterminal_new_pools"))
        now[0] += 30_000
        self.assertTrue(policy.add_dex(MINTS[0]))
        now[0] += 15_001
        self.assertFalse(policy.raw_wanted(MINTS[0]))
        self.assertTrue(policy.add_dex(MINTS[12], "geckoterminal_new_pools"))


class PreLaunchNoBarrierTests(unittest.IsolatedAsyncioTestCase):
    def target(self, mint, cid, **attribution):
        return {
            "mint": mint, "create_id": cid, "creation_signature": "sig" + str(cid),
            "creation_slot": 10, "creator": MINTS[7], "telegram_id": 1,
            "bonding_curve": "actual-curve", "max_trade_sol": 0.005,
            "attribution": {"event_source":"pumpdev", "exclude_mayhem":False,
                            "pre_launch_received_at_ms":int(time.time()*1000), **attribution},
        }

    async def test_fast_candidate_handoff_does_not_wait_for_slow_candidate(self):
        fast, slow = self.target(MINTS[0],1), self.target(MINTS[1],2)
        fast_submitted, slow_started = asyncio.Event(), asyncio.Event()
        slow_release = asyncio.Event()
        submitted = []
        async def holder(creator, mint):
            if mint == slow["mint"]:
                slow_started.set()
                await slow_release.wait()
            return True
        async def rpc(method,path,payload=None):
            if path == "rpc/sniper_pre_launch_ready_targets":
                return [slow,fast]
            if path == "rpc/sniper_pre_launch_vertical_reversal_guard":
                return [{"action":"allow","reason":"clear"}]
            if path == "rpc/sniper_pre_launch_entry_price_gate":
                return [{"action":"allow","reason":"curve_low_entry_ready",
                          "low_price_sol":0.001,"last_price_sol":0.00102,
                          "premium_pct":2.0,"last_event_at":"2026-12-29T11:00:00Z"}]
            if path == "rpc/sniper_pre_launch_claim_complete_diagnostic":
                return {"ok":True}
            raise AssertionError(path)
        async def submit(**kwargs):
            submitted.append(kwargs)
            fast_submitted.set()
            return {"status":"confirmed","orderId":"mock"}
        settings = AsyncMock(return_value={"pre_launch_entry":{"enabled":True}})
        with (patch("sniper_live_engine.PRE_LAUNCH_FRESHNESS_ONLY_MODE",False),
              patch("sniper_execution.live_execution_enabled",return_value=True),
              patch("sniper_execution.live_buy_enabled",return_value=True),
              patch("sniper_execution.live_execution_ready",return_value=True),
              patch("sniper_live_engine._pre_launch_creator_is_holder",side_effect=holder),
              patch("sniper_live_engine.submit_live_order",side_effect=submit)):
            task=asyncio.create_task(pre_launch_entry_worker(rpc,{},settings,admission=AsyncMock(return_value=True)))
            try:
                await asyncio.wait_for(slow_started.wait(),timeout=1)
                await asyncio.wait_for(fast_submitted.wait(),timeout=1)
                self.assertFalse(slow_release.is_set())
                self.assertEqual(submitted[0]["mint"],fast["mint"])
                self.assertEqual(submitted[0]["source_attribution"]["bonding_curve"],"actual-curve")
                self.assertEqual(submitted[0]["source_attribution"]["source_keys"],["pre_launch:pumpdev"])
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

    async def test_freshness_only_mode_hands_off_without_market_guards(self):
        target = self.target(MINTS[0], 3, exclude_mayhem=True)
        done = asyncio.Event()
        async def rpc(method,path,payload=None):
            if path == "rpc/sniper_pre_launch_ready_targets":
                return [target]
            if path == "rpc/sniper_pre_launch_claim_complete_diagnostic":
                done.set()
                return {"ok":True}
            raise AssertionError(path)
        settings = AsyncMock(return_value={"pre_launch_entry":{"enabled":True}})
        with (patch("sniper_live_engine.PRE_LAUNCH_FRESHNESS_ONLY_MODE",True),
              patch("sniper_execution.live_execution_enabled",return_value=True),
              patch("sniper_execution.live_buy_enabled",return_value=True),
              patch("sniper_execution.live_execution_ready",return_value=True),
              patch("sniper_live_engine._get_pump_curve_mayhem_status",new=AsyncMock()) as mayhem,
              patch("sniper_live_engine._pre_launch_creator_is_holder",new=AsyncMock()) as holder,
              patch("sniper_live_engine._entry_risk_budget",side_effect=AssertionError("profitability guard must be bypassed")),
              patch("sniper_live_engine.submit_live_order",new=AsyncMock(
                  return_value={"status":"confirmed","orderId":"freshness-only-order"}
              )) as submit):
            task = asyncio.create_task(
                pre_launch_entry_worker(rpc,{},settings,admission=AsyncMock(return_value=True))
            )
            try:
                await asyncio.wait_for(done.wait(),timeout=1)
                submit.assert_awaited_once()
                mayhem.assert_not_awaited()
                holder.assert_not_awaited()
                self.assertEqual(
                    submit.await_args.kwargs["source_attribution"]["entry_price_gate"]["method"],
                    "freshness_only_observation",
                )
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

    async def test_mayhem_and_vertical_rejections_never_handoff(self):
        unsafe = self.target(MINTS[0],1,exclude_mayhem=True)
        exhausted = self.target(MINTS[1],2)
        done = asyncio.Event()
        completed = []
        released = []
        async def rpc(method,path,payload=None):
            if path == "rpc/sniper_pre_launch_ready_targets":
                return [unsafe,exhausted]
            if path == "rpc/sniper_pre_launch_vertical_reversal_guard":
                self.assertEqual(payload["p_mint"],exhausted["mint"])
                return [{"action":"defer_buy","reason":"vertical"}]
            if path == "rpc/sniper_pre_launch_claim_complete_diagnostic":
                completed.append(payload["p_create_id"])
                return {"ok":True}
            if path == "rpc/sniper_pre_launch_claim_release_diagnostic":
                released.append(payload["p_create_id"])
                done.set()
                return {"ok":True}
            raise AssertionError(path)
        settings=AsyncMock(return_value={"pre_launch_entry":{"enabled":True}})
        with (patch("sniper_live_engine.PRE_LAUNCH_FRESHNESS_ONLY_MODE",False),
              patch("sniper_execution.live_execution_enabled",return_value=True),
              patch("sniper_execution.live_buy_enabled",return_value=True),
              patch("sniper_execution.live_execution_ready",return_value=True),
              patch("sniper_live_engine._get_pump_curve_mayhem_status",new=AsyncMock(return_value=True)),
              patch("sniper_live_engine._pre_launch_creator_is_holder",new=AsyncMock(return_value=True)),
              patch("sniper_live_engine.submit_live_order",new=AsyncMock()) as submit):
            task=asyncio.create_task(pre_launch_entry_worker(rpc,{},settings,admission=AsyncMock(return_value=True)))
            try:
                await asyncio.wait_for(done.wait(),timeout=1)
                submit.assert_not_awaited()
                self.assertCountEqual(completed,[1])
                self.assertCountEqual(released,[2])
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
