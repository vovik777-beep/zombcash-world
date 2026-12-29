"""Behavioral tests: faster guarded execution without changing trading policy."""
import asyncio
import time
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch

import sniper_live_engine as engine
import sniper_execution as execution


class LiveExecutionParallelismTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        for field in ("_LIVE_SELL_PREFLIGHT_COOLDOWNS", "_LIVE_SELL_PROVIDER_COOLDOWNS",
                      "_LIVE_SELL_POSITION_LOCKS", "_LIVE_SELL_ROUTE_FAILURES"):
            cache = getattr(engine, field)
            self.addCleanup(cache.clear)
            cache.clear()

    def row(self, i):
        return {"position_id": f"p{i}", "telegram_id": 7, "mint": f"mint{i}",
                "quantity": "1000", "net_pnl_pct": "-80", "stop_loss_pct": "70",
                "take_profit_pct": "12", "peak_net_pnl_pct": "0",
                "last_mark_at": self.now.isoformat(), "idle_exit_seconds": 3600}

    def request(self, rows, *, blocked=()):
        async def rpc(method, path, payload=None):
            if path == "rpc/sniper_live_open_positions_v3":
                return [dict(r) for r in rows]
            if path == "rpc/sniper_live_sell_blocked_mints":
                return list(blocked)
            return []
        return rpc

    async def test_slow_sell_does_not_block_other_mints_and_concurrency_is_bounded(self):
        rows = [self.row(i) for i in range(5)]
        release = asyncio.Event()
        three_started = asyncio.Event()
        starts = []
        active = peak = 0

        async def submit(**kwargs):
            nonlocal active, peak
            starts.append(kwargs["mint"])
            active += 1
            peak = max(peak, active)
            if active == 3:
                three_started.set()
            try:
                await release.wait()
                return {"status": "confirmed"}
            finally:
                active -= 1

        task = asyncio.create_task(engine.process_live_exit_positions(
            self.request(rows), submit_order=submit, now=self.now))
        try:
            await asyncio.wait_for(three_started.wait(), timeout=1)
            self.assertEqual(peak, 3)
            self.assertCountEqual(starts, ["mint0", "mint1", "mint2"])
            self.assertFalse(task.done())
            release.set()
            result = await asyncio.wait_for(task, timeout=1)
            self.assertEqual(result["triggered"], 5)
            self.assertEqual(peak, 3)
        finally:
            release.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_duplicate_pending_and_locked_mint_never_submit_twice(self):
        rows = [self.row(i) for i in range(4)]
        rows.insert(1, dict(rows[0]))
        blocked = [{"telegram_id": 7, "mint": "mint1"}]
        submit = AsyncMock(return_value={"status": "confirmed"})
        async with engine._live_sell_position_lock(7, "mint2"):
            result = await asyncio.wait_for(engine.process_live_exit_positions(
                self.request(rows, blocked=blocked), submit_order=submit, now=self.now), timeout=1)
        self.assertEqual(result["triggered"], 2)
        self.assertCountEqual([c.kwargs["mint"] for c in submit.await_args_list], ["mint0", "mint3"])

    async def test_unknown_sell_blocks_other_attempt_for_same_mint(self):
        submit = AsyncMock(return_value={"status": "confirmed"})
        rows = [self.row(0), self.row(1)]
        unknown = [{"telegram_id": 7, "mint": "mint0", "side": "sell", "order_id": "old"}]
        with patch.object(engine, "_expire_verified_stale_unknown_sells_for_mint",
                          new=AsyncMock(return_value=[])):
            result = await engine.process_live_exit_positions(
                self.request(rows), submit_order=submit, now=self.now, unknown_sell_orders=unknown)
        self.assertEqual(result["triggered"], 1)
        self.assertEqual(submit.await_args.kwargs["mint"], "mint1")

    async def test_live_scan_keeps_running_while_other_mint_confirms(self):
        rows = [self.row(0), self.row(1)]
        rows[1]["net_pnl_pct"] = "0"
        starts = []
        release = asyncio.Event()
        first_started = asyncio.Event()
        second_started = asyncio.Event()
        inflight = {}

        async def submit(**kwargs):
            starts.append(kwargs["mint"])
            if kwargs["mint"] == "mint0":
                first_started.set()
                await release.wait()
            else:
                second_started.set()
            return {"status": "confirmed"}

        try:
            first = await asyncio.wait_for(engine.process_live_exit_positions(
                self.request(rows), submit_order=submit, now=self.now, inflight_sells=inflight), timeout=1)
            self.assertEqual(first["dispatched"], 1)
            await asyncio.wait_for(first_started.wait(), timeout=1)
            self.assertIn((7, "mint0"), inflight)
            rows[1]["net_pnl_pct"] = "-80"
            second = await asyncio.wait_for(engine.process_live_exit_positions(
                self.request(rows), submit_order=submit, now=self.now, inflight_sells=inflight), timeout=1)
            self.assertEqual(second["dispatched"], 1)
            await asyncio.wait_for(second_started.wait(), timeout=1)
            self.assertEqual(starts, ["mint0", "mint1"])
            self.assertFalse(inflight[(7, "mint0")].done())
        finally:
            release.set()
            await asyncio.gather(*list(inflight.values()), return_exceptions=True)

    async def test_live_lanes_defer_without_queue_and_revalidate_next_scan(self):
        rows = [self.row(i) for i in range(4)]
        releases = [asyncio.Event() for _ in range(4)]
        starts = []
        inflight = {}

        async def submit(**kwargs):
            i = int(kwargs["mint"][-1])
            starts.append(i)
            await releases[i].wait()
            return {"status": "confirmed"}

        try:
            result = await engine.process_live_exit_positions(
                self.request(rows), submit_order=submit, now=self.now, inflight_sells=inflight)
            self.assertEqual(result["dispatched"], 3)
            self.assertEqual(result["execution_deferred"], 1)
            self.assertEqual(len(inflight), 3)
            await asyncio.sleep(0)
            self.assertCountEqual(starts, [0, 1, 2])
            releases[0].set()
            await inflight[(7, "mint0")]
            await asyncio.sleep(0)
            # Fourth mint's exit condition cleared while all lanes were occupied.
            # It must not be sent on a stale queued decision.
            rows[:] = rows[1:]
            rows[-1]["net_pnl_pct"] = "0"
            result = await engine.process_live_exit_positions(
                self.request(rows), submit_order=submit, now=self.now, inflight_sells=inflight)
            self.assertEqual(result["dispatched"], 0)
            self.assertNotIn(3, starts)
            rows[-1]["net_pnl_pct"] = "-80"
            result = await engine.process_live_exit_positions(
                self.request(rows), submit_order=submit, now=self.now, inflight_sells=inflight)
            self.assertEqual(result["dispatched"], 1)
            self.assertEqual(len(inflight), 3)
        finally:
            for event in releases:
                event.set()
            await asyncio.gather(*list(inflight.values()), return_exceptions=True)

    async def test_price_exit_does_not_wait_for_unrelated_idle_momentum(self):
        from datetime import timedelta
        rows = [self.row(0), self.row(1)]
        rows[1]["net_pnl_pct"] = "0"
        rows[1]["last_movement_at"] = (self.now - timedelta(seconds=120)).isoformat()
        rows[1]["idle_exit_seconds"] = 60
        release = asyncio.Event()
        momentum_started = asyncio.Event()
        price_submitted = asyncio.Event()
        base_rpc = self.request(rows)

        async def rpc(method, path, payload=None):
            if path == "rpc/sniper_live_exit_momentum":
                momentum_started.set()
                await release.wait()
                return []
            return await base_rpc(method, path, payload)

        async def submit(**kwargs):
            if kwargs["mint"] == "mint0":
                price_submitted.set()
            return {"status": "confirmed"}

        inflight = {}
        sweep = asyncio.create_task(engine.process_live_exit_positions(
            rpc, submit_order=submit, now=self.now, inflight_sells=inflight))
        try:
            await asyncio.wait_for(momentum_started.wait(), timeout=1)
            await asyncio.wait_for(price_submitted.wait(), timeout=1)
            self.assertFalse(sweep.done())
        finally:
            release.set()
            await asyncio.wait_for(sweep, timeout=1)
            await asyncio.gather(*list(inflight.values()), return_exceptions=True)

    async def test_live_sweep_telemetry_formats_all_lane_counters(self):
        result = {"checked": 4, "triggered": 0, "stale": 0, "errors": 0,
                  "dispatched": 3, "execution_deferred": 1, "inflight": 3}
        with patch.object(engine, "live_execution_ready", return_value=True), \
             patch.object(engine, "live_execution_enabled", return_value=True), \
             patch.object(engine, "_run_priority_live_exit_sweep", new=AsyncMock(return_value=([], result))), \
             patch.object(engine, "_wait_for_live_exit_wake", side_effect=asyncio.CancelledError):
            with self.assertLogs(engine.log.name, level="INFO") as logs:
                with self.assertRaises(asyncio.CancelledError):
                    await engine.live_exit_worker(self.request([]), {})
        self.assertTrue(any("dispatched=3 execution_deferred=1 inflight=3" in line for line in logs.output))

    async def test_preflight_timeout_goes_to_independent_route_at_full_amount(self):
        calls = []
        async def rpc(method, path, payload=None):
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111",
                        "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def simulator(**kwargs):
            calls.append((kwargs["pool"], kwargs["amount"], kwargs["max_slippage_bps"]))
            if kwargs["pool"] == "jupiter":
                await asyncio.sleep(10)
            return {"ok": True, "expectedOut": "1000000", "logs": []}

        with patch.object(engine, "LIVE_SELL_AUTO_PROBE_TIMEOUT_SECONDS", 0.01), \
             patch.object(engine, "get_wallet_token_balance",
                          new=AsyncMock(return_value={"amount": "1000", "decimals": 6})):
            amount, unit, pool = await engine._prepare_safe_live_sell_chunk(
                rpc, telegram_id=7, mint="mint", remaining=Decimal("1000"),
                simulator=simulator, prefer_jupiter=True)
        self.assertEqual((amount, pool), (Decimal("1000"), "auto"))
        self.assertEqual(calls, [("jupiter", 1000.0, 300), ("auto", 1000.0, 300)])

    async def test_transport_failures_cannot_start_illiquidity_parking_timer(self):
        calls = []
        row = self.row(0)
        async def request(method, path, payload=None):
            calls.append(path)
            if path == "rpc/sniper_live_open_positions_v3":
                return [dict(row)]
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111",
                        "status": "active", "custodyMode": "managed"}
            return []
        attempts = []
        async def simulator(**kwargs):
            attempts.append(kwargs["pool"])
            raise TimeoutError("provider unavailable")
        submit = AsyncMock()
        with patch.object(engine, "get_wallet_token_balance",
                          new=AsyncMock(return_value={"amount": "1000", "decimals": 6})):
            result = await engine.process_live_exit_positions(
                request, submit_order=submit, simulate_sell=simulator, now=self.now)
        self.assertEqual(attempts, ["auto", "pump", "raydium", "shrine", "jupiter"])
        self.assertEqual(result["errors"], 1)
        submit.assert_not_awaited()
        self.assertNotIn("rpc/sniper_live_position_note_exit_unavailable", calls)
        self.assertNotIn("rpc/sniper_live_position_park_after_exit_failure", calls)
        remaining = engine._LIVE_SELL_PREFLIGHT_COOLDOWNS[(7, row["mint"])] - time.monotonic()
        self.assertGreater(remaining, 0)
        self.assertLessEqual(remaining, engine.LIVE_SELL_TRANSIENT_PROBE_RETRY_SECONDS)

    async def test_unsigned_jupiter_quote_rejection_uses_bounded_preflight_retry(self):
        keypair = Mock()
        keypair.pubkey.return_value = "wallet"
        kwargs = dict(public_key="wallet", secret_key_base58="test", mint="mint", side="sell",
                      amount=1000.0, max_slippage_bps=300)
        with patch.object(execution, "live_execution_enabled", return_value=True), \
             patch.object(execution, "Keypair", Mock(from_base58_string=Mock(return_value=keypair))), \
             patch.object(execution, "_jupiter_get_order", new=AsyncMock(
                 side_effect=execution.LiveExecutionError("jupiter_order_http_400_provider_rejected"))), \
             patch.object(execution, "_sign_jupiter_transaction") as signer:
            with self.assertRaisesRegex(execution.LiveExecutionError, "^jupiter_sell_preflight_failed$"):
                await execution.execute_jupiter_local_trade(**kwargs)
            signer.assert_not_called()

        with patch.object(execution, "live_execution_enabled", return_value=True), \
             patch.object(execution, "Keypair", Mock(from_base58_string=Mock(return_value=keypair))), \
             patch.object(execution, "_jupiter_get_order", new=AsyncMock(
                 side_effect=execution.LiveExecutionError("jupiter_order_http_429_provider_rejected"))):
            with self.assertRaisesRegex(execution.LiveExecutionError, "^jupiter_order_http_429_provider_rejected$"):
                await execution.execute_jupiter_local_trade(**kwargs)

    async def test_failed_fallback_preserves_prior_shrine_signature(self):
        shrine_result = {"status": "failed", "signature": "signature",
                         "errorCode": "shrine_rpc_rejected_-32002"}
        with patch.object(execution, "execute_shrine_local_trade", new=AsyncMock(return_value=shrine_result)), \
             patch.object(execution, "execute_jupiter_local_trade", new=AsyncMock(
                 side_effect=execution.LiveExecutionError("jupiter_sell_preflight_failed"))) as fallback:
            result = await execution.execute_pumpportal_local_trade(
                public_key="wallet", secret_key_base58="test", mint="mint", side="sell",
                amount=1000.0, max_slippage_bps=300, pool="shrine")
        fallback.assert_awaited_once()
        self.assertEqual(result, shrine_result)

    async def test_ready_prelaunch_buy_does_not_wait_for_other_confirmation(self):
        targets = [
            {"mint": f"mint{i}", "create_id": i, "creation_signature": f"signature{i}",
             "creation_slot": 10, "creator": "creator", "telegram_id": 7,
             "bonding_curve": f"curve{i}", "max_trade_sol": 0.002,
             "attribution": {"pre_launch_received_at_ms": int(time.time() * 1000),
                             "event_source": "pumpdev", "exclude_mayhem": False}}
            for i in range(1, 5)
        ]
        async def rpc(method, path, payload=None):
            if path == "rpc/sniper_pre_launch_ready_targets":
                limit = payload["p_limit"]
                batch = targets[:limit]
                del targets[:limit]
                return batch
            return True
        release = asyncio.Event()
        two_started = asyncio.Event()
        completed = asyncio.Event()
        active = peak = 0
        submits = []
        async def submit(**kwargs):
            nonlocal active, peak
            submits.append(kwargs)
            active += 1
            peak = max(peak, active)
            if active == 2:
                two_started.set()
            try:
                await release.wait()
                if len(submits) == 4:
                    completed.set()
                return {"status": "confirmed", "orderId": kwargs["client_order_id"]}
            finally:
                active -= 1
        state = {}
        with patch.object(engine, "PRE_LAUNCH_FRESHNESS_ONLY_MODE", True), \
             patch.object(engine, "_schedule_live_profitability_refresh"), \
             patch("sniper_execution.live_execution_ready", return_value=True), \
             patch("sniper_execution.live_execution_enabled", return_value=True), \
             patch("sniper_execution.live_buy_enabled", return_value=True), \
             patch.object(engine, "submit_live_order", side_effect=submit):
            task = asyncio.create_task(engine.pre_launch_entry_worker(
                rpc, state, AsyncMock(return_value={"pre_launch_entry": {"enabled": True}}),
                admission=AsyncMock(return_value=True)))
            try:
                await asyncio.wait_for(two_started.wait(), timeout=1)
                self.assertEqual(peak, 2)
                self.assertEqual(len(submits), 2)
                release.set()
                await asyncio.wait_for(completed.wait(), timeout=1)
                self.assertEqual(len({s["client_order_id"] for s in submits}), 4)
                self.assertEqual(peak, 2)
                self.assertTrue(all(s["amount"] == 0.002 and s["pool"] == "pump" for s in submits))
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()

