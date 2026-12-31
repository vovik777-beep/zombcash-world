"""Mock-only regression tests: no provider or Solana requests."""
import asyncio
import base64
import os
import time
import unittest
from unittest.mock import AsyncMock, patch

from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.signature import Signature
from solders.transaction import VersionedTransaction
import sniper_execution as execution


class PreLaunchBuilderRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.key = Keypair()
        self.reserve = AsyncMock()
        self.args = dict(public_key=str(self.key.pubkey()),
                         secret_key_base58=str(self.key),
                         mint=str(Keypair().pubkey()), side="buy",
                         amount=0.002, max_slippage_bps=300,
                         priority_fee_sol=0.000001, pool="pump",
                         before_broadcast=self.reserve)
        self.env = patch.dict(os.environ, {"HELIUS_RPC_URL": "https://rpc.invalid"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.live = patch.object(execution, "live_execution_enabled", return_value=True)
        self.live.start()
        self.addCleanup(self.live.stop)

    async def test_repeated_400_uses_one_independent_builder_before_reservation(self):
        builder = AsyncMock(side_effect=execution.LiveExecutionError("pumpportal_http_400"))
        shrine = AsyncMock(return_value={"status": "confirmed", "executionRoute": "shrine"})
        with patch.object(execution, "_build_signed_pumpportal_transaction", builder), \
             patch.object(execution, "execute_shrine_local_trade", shrine):
            result = await execution.execute_pumpportal_local_trade(
                **self.args, pre_launch_entry=True, pre_launch_deadline=time.monotonic()+20)
        self.assertEqual(result["executionRoute"], "shrine")
        self.assertEqual(builder.await_count, 2)
        shrine.assert_awaited_once()
        self.assertIs(shrine.await_args.kwargs["before_broadcast"], self.reserve)
        self.assertLessEqual(shrine.await_args.kwargs["pump_fallback_deadline"], time.monotonic()+6)
        self.reserve.assert_not_awaited()

    async def test_no_fallback_for_non_400(self):
        with patch.object(execution, "_build_signed_pumpportal_transaction",
                          AsyncMock(side_effect=execution.LiveExecutionError("pumpportal_http_429"))), \
             patch.object(execution, "execute_shrine_local_trade", AsyncMock()) as shrine:
            with self.assertRaisesRegex(execution.LiveExecutionError, "buy_prebroadcast_pumpportal_http_429"):
                await execution.execute_pumpportal_local_trade(
                    **self.args, pre_launch_entry=True, pre_launch_deadline=time.monotonic()+20)
        shrine.assert_not_awaited()
        self.reserve.assert_not_awaited()

    async def test_expired_event_never_builds_or_reserves(self):
        with patch.object(execution, "_build_signed_pumpportal_transaction", AsyncMock()) as builder:
            with self.assertRaisesRegex(execution.LiveExecutionError, "pre_launch_build_deadline_expired"):
                await execution.execute_pumpportal_local_trade(
                    **self.args, pre_launch_entry=True, pre_launch_deadline=time.monotonic()-1)
        builder.assert_not_awaited()
        self.reserve.assert_not_awaited()

    async def test_required_usdc_quote_cannot_fall_back_to_sol(self):
        with patch.object(execution, "execute_jupiter_local_trade",
                          AsyncMock(side_effect=execution.LiveExecutionError("jupiter_order_http_400_no_route"))), \
             patch.object(execution, "_build_signed_pumpportal_transaction", AsyncMock()) as builder:
            with self.assertRaisesRegex(execution.LiveExecutionError, "jupiter_order_http_400_no_route"):
                await execution.execute_pumpportal_local_trade(
                    **{**self.args, "pool": "jupiter"}, pre_launch_entry=True,
                    required_quote_mint=execution.USDC_MINT)
        builder.assert_not_awaited()
        self.reserve.assert_not_awaited()

    async def test_shrine_fallback_cost_failure_cannot_reserve_or_relay(self):
        msg = MessageV0.try_compile(self.key.pubkey(), [], [], Hash.default())
        tx = VersionedTransaction.populate(msg, [Signature.default()])
        order = {"tx": base64.b64encode(bytes(tx)).decode("ascii"), "expectedOut": "100"}
        with patch.object(execution, "_shrine_get_buy_order", AsyncMock(return_value=order)), \
             patch.object(execution, "_simulate_shrine_order", AsyncMock(return_value={"ok": True})), \
             patch.object(execution, "_shrine_buy_simulation_safe", return_value=True), \
             patch.object(execution, "_guard_pump_buy_cost", AsyncMock(side_effect=execution.LiveExecutionError("pump_buy_cost_over_cap"))) as guard, \
             patch.object(execution, "_broadcast_signed_transaction_via_rpc", AsyncMock()) as relay:
            with self.assertRaisesRegex(execution.LiveExecutionError, "pump_buy_cost_over_cap"):
                await execution.execute_shrine_local_trade(
                    **{**self.args, "pool": "shrine"}, pump_fallback_deadline=time.monotonic()+5)
        guard.assert_awaited_once()
        self.reserve.assert_not_awaited()
        relay.assert_not_awaited()

    async def test_shrine_fallback_guard_then_reserve_then_relay(self):
        msg = MessageV0.try_compile(self.key.pubkey(), [], [], Hash.default())
        tx = VersionedTransaction.populate(msg, [Signature.default()])
        order = {"tx": base64.b64encode(bytes(tx)).decode("ascii"), "expectedOut": "100"}
        steps = []
        async def guard(*args, **kwargs):
            steps.append("cost")
        async def reserve(*args, **kwargs):
            self.assertEqual(args[2], "shrine")
            steps.append("reserve")
        async def relay(*args, **kwargs):
            steps.append("relay")
            return {"status": "confirmed"}
        with patch.object(execution, "_shrine_get_buy_order", AsyncMock(return_value=order)), \
             patch.object(execution, "_simulate_shrine_order", AsyncMock(return_value={"ok": True})), \
             patch.object(execution, "_shrine_buy_simulation_safe", return_value=True), \
             patch.object(execution, "_guard_pump_buy_cost", side_effect=guard), \
             patch.object(execution, "_broadcast_signed_transaction_via_rpc", side_effect=relay):
            result = await execution.execute_shrine_local_trade(
                **{**self.args, "pool": "shrine", "before_broadcast": reserve},
                pump_fallback_deadline=time.monotonic()+5)
        self.assertEqual(result["executionRoute"], "shrine")
        self.assertEqual(steps, ["cost", "reserve", "relay"])


if __name__ == "__main__":
    unittest.main()
