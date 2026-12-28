import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from sniper_live_engine import (
    _boost_candidate_priority, _live_price_exit_reason,
    _staged_exit_target_quantity, _verified_retryable_exit_balance,
    _submit_live_sell_in_chunks, process_live_exit_positions,
)


NOW = datetime(2026, 12, 21, 22, tzinfo=timezone.utc)
MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


def candidate(age, metrics=None, observed_age=None):
    detail = {
        "source_message_at": (NOW - timedelta(seconds=age)).isoformat(),
        "observed_at": (NOW - timedelta(seconds=age if observed_age is None else observed_age)).isoformat(),
        "metrics": metrics or {},
    }
    return {"execution_route": "boost_listing", "source_details": {
        "discovery_source_details": {"gmgn_signal": detail, "telegram:gmgn": detail},
    }}


class GmgnRankingTests(unittest.TestCase):
    def test_fresh_quality_signal_precedes_overheated_signal(self):
        good = candidate(20, {"market_cap_usd": 2700, "holders": 12, "volume_5m_usd": 1000, "price_change_5m_pct": 20})
        late = candidate(20, {"market_cap_usd": 100000, "holders": 250, "volume_5m_usd": 40000, "price_change_5m_pct": 500})
        self.assertGreater(_boost_candidate_priority(good, NOW), _boost_candidate_priority(late, NOW))

    def test_old_message_not_revived_by_fresh_observation(self):
        self.assertEqual(_boost_candidate_priority(candidate(600, {"market_cap_usd": 2500}, 2), NOW), 0)

    def test_unknown_metrics_are_not_rejected_or_nonfinite(self):
        self.assertGreater(_boost_candidate_priority(candidate(15, {"holders": "nan", "market_cap_usd": "bad"}), NOW), 0)
        self.assertEqual(_boost_candidate_priority({"source_details": None}, NOW), 0)

    def test_redundant_signal_tags_do_not_increase_priority(self):
        row = candidate(10, {"market_cap_usd": 2500})
        doubled = _boost_candidate_priority(row, NOW)
        row["source_details"]["discovery_source_details"].pop("gmgn_signal")
        self.assertEqual(_boost_candidate_priority(row, NOW), doubled)


class GmgnExitTests(unittest.IsolatedAsyncioTestCase):
    def test_all_staged_pump_routes_use_configured_first_target(self):
        row = {"execution_route": "boost_listing", "net_pnl_pct": 12,
               "peak_net_pnl_pct": 12, "take_profit_pct": 12,
               "stop_loss_pct": 60, "max_slippage_bps": 300, "trailing_distance_pct": 9}
        self.assertEqual(_live_price_exit_reason(row, stage=0, staged=True), "take_profit_stage_1")
        self.assertEqual(_live_price_exit_reason({**row, "execution_route": "pump"}, stage=0, staged=True), "take_profit_stage_1")
        self.assertEqual(_live_price_exit_reason({**row, "execution_route": "jupiter"}, stage=0, staged=True), "take_profit")
        self.assertEqual(_live_price_exit_reason({**row, "net_pnl_pct": 25}, stage=1, staged=True), "take_profit_stage_2")

    def test_35_percent_stop_triggers_before_deep_drawdown(self):
        row = {
            "execution_route": "pump", "take_profit_pct": 12,
            "stop_loss_pct": 35, "max_slippage_bps": 300,
            "trailing_distance_pct": 9, "peak_net_pnl_pct": 0,
        }
        self.assertEqual(_live_price_exit_reason({**row, "net_pnl_pct": -32.5}, stage=0, staged=True), "stop")
        self.assertIsNone(_live_price_exit_reason({**row, "net_pnl_pct": -30}, stage=0, staged=True))
        dex = {**row, "execution_route": "jupiter", "net_pnl_pct": -35}
        self.assertEqual(_live_price_exit_reason(dex, stage=0, staged=True), "stop")

    def test_partial_targets_use_original_quantity(self):
        row = {"entry_token_amount": "1000"}
        self.assertEqual(_staged_exit_target_quantity(row, Decimal("900"), 0), Decimal("200"))
        self.assertEqual(_staged_exit_target_quantity(row, Decimal("700"), 0), Decimal("0"))
        self.assertEqual(_staged_exit_target_quantity(row, Decimal("600"), 1), Decimal("200"))

    async def test_confirmed_partial_never_arms_recovery(self):
        request = AsyncMock(side_effect=[True, {"publicKey": "wallet", "orderStatus": "confirmed", "signature": None}])
        with patch("sniper_live_engine.get_wallet_token_balance", new_callable=AsyncMock) as balance:
            self.assertFalse(await _verified_retryable_exit_balance(request, "order", MINT))
            balance.assert_not_awaited()

    async def test_reconciled_failed_order_can_retry(self):
        request = AsyncMock(side_effect=[True, {"publicKey": "wallet", "orderStatus": "failed", "signature": None}])
        with patch("sniper_live_engine.get_wallet_token_balance", new=AsyncMock(return_value={"amount": "10"})):
            self.assertTrue(await _verified_retryable_exit_balance(request, "order", MINT))

    async def test_confirmed_partial_has_no_new_exit_intent(self):
        row = {
            "position_id": "p", "telegram_id": 7, "mint": MINT, "execution_route": "boost_listing",
            "quantity": "700", "entry_token_amount": "1000", "last_exit_order_id": "o",
            "last_exit_status": "confirmed", "net_pnl_pct": "14", "peak_net_pnl_pct": "14",
            "take_profit_pct": "12", "stop_loss_pct": "60", "last_mark_at": NOW.isoformat(),
            "last_movement_at": NOW.isoformat(), "idle_exit_seconds": 300,
        }
        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_open_positions_v3":
                return [row]
            if path == "rpc/sniper_live_position_exit_stages":
                return [{"position_id": "p", "exit_stage": 1}]
            if path in ("rpc/sniper_live_sell_blocked_mints", "rpc/sniper_live_flash_dump_mints"):
                return []
            raise AssertionError("Unexpected recovery request: " + path)
        submit = AsyncMock()
        result = await process_live_exit_positions(request, submit_order=submit, now=NOW)
        self.assertEqual(result["triggered"], 0)
        self.assertEqual(result["errors"], 0)
        submit.assert_not_awaited()

    async def test_atomic_unit_rounding_completes_partial(self):
        # 30% target contains a fractional atomic unit. The confirmed chunk
        # is complete; no second uneconomic transaction may be attempted.
        initial = Decimal("10.000001")
        target = Decimal("3.000000300")
        chunk = Decimal("3.000000")
        request = AsyncMock(side_effect=[True, [{"position_id": "p", "telegram_id": 7,
                                                "quantity": str(initial-chunk)}]])
        submit = AsyncMock(return_value={"status": "confirmed", "fillApplied": True})
        with patch("sniper_live_engine._prepare_safe_live_sell_chunk", new=AsyncMock(return_value=(chunk, Decimal("0.000001"), "jupiter"))) as preflight:
            result = await _submit_live_sell_in_chunks(request, telegram_id=7, position_id="p", mint=MINT,
                initial_quantity=initial, target_quantity=target, submit_order=submit, simulator=AsyncMock(), prefer_jupiter=True)
        self.assertEqual(result["status"], "confirmed")
        self.assertFalse(result["closed"])
        self.assertEqual(preflight.await_count, 1)
        self.assertEqual(submit.await_count, 1)
        self.assertTrue(preflight.call_args.kwargs["prefer_jupiter"])


if __name__ == "__main__":
    unittest.main()
