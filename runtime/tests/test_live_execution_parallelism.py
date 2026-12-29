"""Behavioral tests: faster guarded execution without changing trading policy."""
import asyncio
import time
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import sniper_live_engine as engine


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

    async def test_ready_prelaunch_buy_does_not_wait_for_other_confirmation(self):
        targets = [
            {"mint": f"mint{i}", "create_id": i, "creation_signature": f"signature{i}",
             "creation_slot": 10, "creator": "creator", "telegram_id": 7,
             "bonding_curve": f"curve{i}", "max_trade_sol": 0.002,
             "attribution": {"pre_launch_received_at_ms": int(time.time() * 1000),
                             "event_source": "pumpdev", "exclude_mayhem": False}}
            for i in range(1, 5)
        ]
        claimed = False
        async def rpc(method, path, payload=None):
            nonlocal claimed
            if path == "rpc/sniper_pre_launch_ready_targets":
                if claimed:
                    return []
                claimed = True
                return targets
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
