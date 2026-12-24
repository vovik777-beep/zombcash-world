from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from sniper_live_engine import process_live_exit_positions


ENGINE = (
    Path(__file__).resolve().parents[1] / "sniper_live_engine.py"
).read_text(encoding="utf-8")

NOW = datetime(2026, 12, 24, 14, 5, tzinfo=timezone.utc)
VERTICAL_MINT = "VerticalGuardIntegrationMint"


class VerticalGuardExitWorkerIntegrationTests(unittest.TestCase):
    def test_existing_exit_worker_evaluates_vertical_guard_for_open_positions(self):
        self.assertIn('"rpc/sniper_live_vertical_reversal_guard"', ENGINE)
        self.assertIn('payload={"p_mint": position_mint, "p_source_details": {}}', ENGINE)
        self.assertIn('guard_row.get("action") == "emergency_exit"', ENGINE)

    def test_vertical_exit_is_prioritized_and_revalidated_under_sell_lock(self):
        self.assertIn("vertical_emergency_mints", ENGINE)
        self.assertIn('reason = "vertical_reversal"', ENGINE)
        self.assertIn('elif reason == "vertical_reversal":', ENGINE)
        self.assertIn('fresh_guard.get("action") != "emergency_exit"', ENGINE)
        self.assertIn('emergency=(reason in {"flash_dump", "vertical_reversal"})', ENGINE)

    def test_vertical_exit_uses_existing_priority_sell_executor(self):
        self.assertIn("result = await _run_priority_live_sell(", ENGINE)
        self.assertIn('reason in {"flash_dump", "vertical_reversal"}', ENGINE)

    def test_buy_and_exit_counters_are_exposed_in_runtime_logs(self):
        self.assertIn('"vertical_deferred": vertical_deferred', ENGINE)
        self.assertIn('"vertical_emergency_exit": vertical_emergency_exit', ENGINE)
        self.assertIn("vertical_deferred=%s vertical_emergency_exit=%s", ENGINE)
        self.assertIn("vertical_guard_errors=%s", ENGINE)

    def test_vertical_emergency_bypasses_unrelated_stale_mark_probe_budget(self):
        self.assertIn(
            'if not mark_is_fresh and reason not in {"flash_dump", "vertical_reversal"}:',
            ENGINE,
        )

    def test_exact_zombcash_mint_remains_excluded_from_vertical_guard(self):
        self.assertIn("6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump", ENGINE)


class VerticalGuardExitWorkerBehaviorTests(unittest.IsolatedAsyncioTestCase):
    def _position(self):
        return {
            "position_id": "11111111-1111-4111-8111-111111111111",
            "telegram_id": 7,
            "mint": VERTICAL_MINT,
            "quantity": "1000",
            "net_pnl_pct": "0",
            "take_profit_pct": "12",
            "stop_loss_pct": "15",
            "peak_net_pnl_pct": "0",
            "trailing_distance_pct": "8",
            "idle_exit_seconds": 3600,
            "last_mark_at": (NOW - timedelta(seconds=30)).isoformat(),
            "last_movement_at": (NOW - timedelta(seconds=1)).isoformat(),
            "last_exit_order_id": None,
            "execution_route": "pump",
        }

    def _request(self, position, guard_actions):
        guard_calls = []
        priorities = []
        positions = position if isinstance(position, list) else [position]

        @asynccontextmanager
        async def priority_context(priority):
            priorities.append(priority)
            yield

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_sell_blocked_mints":
                return []
            if path == "rpc/sniper_live_open_positions_v3":
                return [dict(item) for item in positions]
            if path == "rpc/sniper_live_position_exit_stages":
                return []
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            if path == "rpc/sniper_live_vertical_reversal_guard":
                guard_calls.append(payload)
                action = guard_actions.pop(0)
                return [{"action": action, "reason": "post_spike_momentum_fade"}]
            if path == "rpc/sniper_live_position_clear_exit_unavailable":
                return None
            raise AssertionError(f"Unexpected RPC path: {path}")

        request.priority_context = priority_context
        return request, guard_calls, priorities

    async def test_emergency_uses_existing_priority_sell_with_stale_mark(self):
        request, guard_calls, priorities = self._request(
            self._position(), ["emergency_exit", "emergency_exit"]
        )
        priority_sell = AsyncMock(return_value={"status": "confirmed"})

        with patch(
            "sniper_live_engine._expire_verified_stale_unknown_sells_for_mint",
            new=AsyncMock(),
        ), patch(
            "sniper_live_engine._run_priority_live_sell",
            new=priority_sell,
        ):
            result = await process_live_exit_positions(request, now=NOW)

        self.assertEqual(len(guard_calls), 2)
        self.assertEqual(priorities, ["sell", "sell"])
        priority_sell.assert_awaited_once()
        self.assertTrue(priority_sell.await_args.kwargs["emergency"])
        self.assertEqual(result["triggered"], 1)
        self.assertEqual(result["vertical_emergency_exit"], 1)

    async def test_expired_emergency_signal_is_revalidated_and_never_submitted(self):
        request, guard_calls, priorities = self._request(
            self._position(), ["emergency_exit", "allow"]
        )
        priority_sell = AsyncMock(return_value={"status": "confirmed"})

        with patch(
            "sniper_live_engine._expire_verified_stale_unknown_sells_for_mint",
            new=AsyncMock(),
        ), patch(
            "sniper_live_engine._run_priority_live_sell",
            new=priority_sell,
        ):
            result = await process_live_exit_positions(request, now=NOW)

        self.assertEqual(len(guard_calls), 2)
        self.assertEqual(priorities, ["sell", "sell"])
        priority_sell.assert_not_awaited()
        self.assertEqual(result["triggered"], 0)
        self.assertEqual(result["changed_signal"], 1)


if __name__ == "__main__":
    unittest.main()
