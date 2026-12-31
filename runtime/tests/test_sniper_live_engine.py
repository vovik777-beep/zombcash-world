import asyncio
import unittest
import time
from pathlib import Path
from decimal import Decimal
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from contextlib import asynccontextmanager

from sniper_live_engine import (
    LiveDatabaseHealthUnavailable,
    LIVE_ENTRY_DATABASE_CHECKS,
    LIVE_EXIT_DATABASE_CHECKS,
    LIVE_SELL_PREFLIGHT_COOLDOWN_SECONDS,
    _LIVE_DB_HEALTH_FAILURE_TTL_SECONDS,
    _EXPIRED_UNKNOWN_SELL_MINT_CHECKS,
    _LIVE_SELL_PREFLIGHT_COOLDOWNS,
    _LIVE_SELL_PROVIDER_COOLDOWNS,
    _live_sell_preflight_cooldown_active,
    _live_sell_provider_rate_limited,
    _record_live_sell_provider_rate_limit,
    _configured_live_sell_chunk_limit,
    _prepare_safe_live_sell_chunk,
    _submit_live_sell_in_chunks,
    _verified_retryable_exit_balance,
    _live_sell_position_lock,
    _effective_stop_loss_trigger_pct,
    _stagnant_momentum_decision,
    _stagnant_exit_reason,
    _select_live_entry_candidates,
    _boost_listing_order_ids,
    _is_gecko_gmgn_cto_combo,
    _prioritize_gecko_gmgn_cto,
    _live_entry_lot_size,
    _live_database_missing_checks,
    _run_priority_live_entry_candidates,
    _wait_for_live_entry_wake,
    _run_priority_live_sell,
    live_entry_worker,
    live_exit_worker,
    manual_close_live_position,
    process_live_entry_candidates,
    process_live_exit_positions,
    _pre_launch_creator_is_holder,
)


class StagnantMomentumDecisionTests(unittest.TestCase):
    def test_two_independent_buyers_with_positive_flow_defer_stagnant_exit(self):
        self.assertEqual(_stagnant_momentum_decision({
            "buy_count": 4, "unique_buyers": 3, "sell_count": 1,
            "buy_sol": "0.004", "sell_sol": "0.001",
            "first_price_sol": "0.00001", "last_price_sol": "0.0000101",
        }), "hold")

    def test_clear_sell_imbalance_and_price_drop_accelerate_exit(self):
        self.assertEqual(_stagnant_momentum_decision({
            "buy_count": 1, "unique_buyers": 1, "sell_count": 4,
            "buy_sol": "0.001", "sell_sol": "0.004",
            "first_price_sol": "0.00001", "last_price_sol": "0.0000097",
        }), "accelerate")

    def test_positive_flow_defers_only_for_maximum_sixty_seconds(self):
        stats = {"buy_count": 3, "unique_buyers": 2, "sell_count": 0,
                 "buy_sol": "0.003", "sell_sol": "0",
                 "first_price_sol": "0.00001", "last_price_sol": "0.00001"}
        self.assertIsNone(_stagnant_exit_reason(stats, idle_age_seconds=30))
        self.assertEqual(_stagnant_exit_reason(stats, idle_age_seconds=60), "stagnant")

    def test_weak_or_missing_flow_keeps_neutral_stagnant_policy(self):
        self.assertEqual(_stagnant_momentum_decision(None), "neutral")
        self.assertEqual(_stagnant_momentum_decision({
            "buy_count": 1, "unique_buyers": 1, "sell_count": 1,
            "buy_sol": "0.001", "sell_sol": "0.001",
            "first_price_sol": "0.00001", "last_price_sol": "0.00001",
        }), "neutral")


class GeckoGmgnCtoExactComboTests(unittest.TestCase):
    def setUp(self):
        self.combo = {
            "max_trade_sol": 0.002,
            "source_details": {
                "launch_source": "geckoterminal_new_pools",
                "discovery_source_keys": ["geckoterminal_new_pools", "gmgn_cto"],
                "discovery_source_details": {"gmgn_cto": {"source_message_at": "2026-12-25T00:00:00Z"}},
            },
            "source_keys": ["geckoterminal_new_pools", "gmgn_cto"],
        }

    def test_exact_pair_always_uses_configured_lot_even_with_legacy_double_flag(self):
        self.assertTrue(_is_gecko_gmgn_cto_combo(self.combo))
        with patch.dict("os.environ", {}, clear=True):
            self.assertAlmostEqual(_live_entry_lot_size(self.combo), 0.002)
        with patch.dict("os.environ", {"SNIPER_ENABLE_LEGACY_GECKO_GMGN_DOUBLE_LOT": "1"}, clear=True):
            self.assertAlmostEqual(_live_entry_lot_size(self.combo), 0.002)

    def test_every_strategy_uses_its_configured_lot_without_multipliers(self):
        for row in (
            {"max_trade_sol": 0.002, "execution_route": "dex"},
            {"max_trade_sol": 0.002, "execution_route": "boost_listing"},
            {"max_trade_sol": 0.002, "execution_route": "pre_launch"},
            {"max_trade_sol": 0.002, "execution_route": "pump"},
        ):
            self.assertAlmostEqual(_live_entry_lot_size(row), 0.002)

    def test_gecko_source_alone_does_not_get_priority_or_double_lot(self):
        row = {
            "max_trade_sol": 0.002,
            "source_details": {"discovery_source_keys": ["geckoterminal_new_pools", "gmgn_signal"]},
            "source_keys": ["geckoterminal_new_pools"],
        }
        self.assertFalse(_is_gecko_gmgn_cto_combo(row))
        self.assertAlmostEqual(_live_entry_lot_size(row), 0.002)

    def test_gmgn_cto_alone_does_not_get_priority_or_double_lot(self):
        row = {
            "max_trade_sol": 0.002,
            "source_details": {"discovery_source_keys": ["gmgn_cto"]},
            "source_keys": ["gmgn_cto"],
        }
        self.assertFalse(_is_gecko_gmgn_cto_combo(row))
        self.assertAlmostEqual(_live_entry_lot_size(row), 0.002)

    def test_boost_order_id_is_amount_versioned_but_keeps_legacy_lookup_id(self):
        amount_id_a, legacy_a = _boost_listing_order_ids(7, MINT, "2026-12-28T12:00:00Z", "0.001")
        amount_id_b, legacy_b = _boost_listing_order_ids(7, MINT, "2026-12-28T12:00:00Z", "0.005")
        amount_id_b_float, legacy_b_float = _boost_listing_order_ids(7, MINT, "2026-12-28T12:00:00Z", 0.005)
        self.assertNotEqual(amount_id_a, amount_id_b)
        self.assertEqual(amount_id_b, amount_id_b_float)
        self.assertEqual(legacy_a, legacy_b)
        self.assertEqual(legacy_b, legacy_b_float)

    def test_priority_sort_has_no_exact_pair_override_by_default(self):
        ordinary_a = {"source_details": {"discovery_source_keys": ["gmgn_cto"]}}
        ordinary_b = {"source_details": {"discovery_source_keys": ["geckoterminal_new_pools", "gmgn_signal"]}}
        rows = [ordinary_a, ordinary_b, self.combo]
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(_prioritize_gecko_gmgn_cto(rows), rows)
        with patch.dict("os.environ", {"SNIPER_ENABLE_LEGACY_GECKO_GMGN_DOUBLE_LOT": "1"}, clear=True):
            self.assertEqual(_prioritize_gecko_gmgn_cto(rows), [self.combo, ordinary_a, ordinary_b])


MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
PUMPFUN_MINT = "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump"
NOW = datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc)


class PreLaunchCreatorHolderGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_creator_in_top20_owner_set_passes(self):
        largest = {"value": [{"address": "TokenAccount1"}]}
        parsed = {"value": [{"data": {"parsed": {"info": {
            "owner": "Creator111", "mint": PUMPFUN_MINT
        }}}}]}
        with patch("sniper_live_engine._solana_rpc_call",
                   new=AsyncMock(side_effect=[largest, parsed])) as rpc:
            self.assertTrue(await _pre_launch_creator_is_holder("Creator111", PUMPFUN_MINT))
            self.assertEqual(rpc.await_count, 2)
            self.assertEqual(rpc.await_args_list[0].args[0], "getTokenLargestAccounts")
            self.assertEqual(rpc.await_args_list[1].args[0], "getMultipleAccounts")

    async def test_creator_not_in_top20_is_rejected(self):
        largest = {"value": [{"address": "TokenAccount1"}]}
        parsed = {"value": [{"data": {"parsed": {"info": {
            "owner": "OtherWallet", "mint": PUMPFUN_MINT
        }}}}]}
        with patch("sniper_live_engine._solana_rpc_call",
                   new=AsyncMock(side_effect=[largest, parsed])):
            self.assertFalse(await _pre_launch_creator_is_holder("Creator111", PUMPFUN_MINT))

    async def test_rpc_failure_fails_closed(self):
        with patch("sniper_live_engine._solana_rpc_call", new=AsyncMock(return_value=None)):
            with self.assertRaisesRegex(RuntimeError, "top20_holders_response_invalid"):
                await _pre_launch_creator_is_holder("Creator111", PUMPFUN_MINT)

    async def test_unresolved_top20_account_fails_closed(self):
        largest = {"value": [{"address": "TokenAccount1"}]}
        parsed = {"value": [None]}
        with patch("sniper_live_engine._solana_rpc_call",
                   new=AsyncMock(side_effect=[largest, parsed])):
            with self.assertRaisesRegex(RuntimeError, "top20_holders_unresolved"):
                await _pre_launch_creator_is_holder("Creator111", PUMPFUN_MINT)

    async def test_missing_creator_fails_closed_without_rpc(self):
        with patch("sniper_live_engine._solana_rpc_call", new=AsyncMock()) as rpc:
            self.assertFalse(await _pre_launch_creator_is_holder("", PUMPFUN_MINT))
            rpc.assert_not_awaited()


class LiveEngineTests(unittest.IsolatedAsyncioTestCase):
    async def test_signed_failed_sell_retry_requires_chain_failed_or_proven_absence(self):
        signature = "1" * 88
        calls = []

        async def request(method, path, payload=None):
            calls.append((path, payload))
            if path == "rpc/sniper_live_exit_retry_allowed":
                return True
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "publicKey": "11111111111111111111111111111111",
                    "orderStatus": "failed",
                    "signature": signature,
                }
            raise AssertionError(path)

        balance = AsyncMock(return_value={"amount": "12.5", "rawAmount": "12500000", "decimals": 6})
        with patch("sniper_live_engine.fetch_signature_status", new=AsyncMock(return_value={
            "confirmationStatus": "confirmed", "err": None,
        })), patch("sniper_live_engine.get_wallet_token_balance", new=balance):
            allowed = await _verified_retryable_exit_balance(request, "order-1", MINT)
        self.assertFalse(allowed)
        balance.assert_not_awaited()

        with patch("sniper_live_engine.fetch_signature_status", new=AsyncMock(return_value={
            "confirmationStatus": "confirmed", "err": {"InstructionError": [0, "Custom"]},
        })), patch("sniper_live_engine.get_wallet_token_balance", new=balance):
            allowed = await _verified_retryable_exit_balance(request, "order-1", MINT)
        self.assertTrue(allowed)
        balance.assert_awaited_once()

    async def test_confirmed_sell_is_never_retried_even_if_wallet_has_remaining_tokens(self):
        signature = "1" * 88
        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_exit_retry_allowed":
                return True
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "publicKey": "11111111111111111111111111111111",
                    "orderStatus": "confirmed", "hasFill": True, "signature": signature,
                }
            raise AssertionError(path)
        balance = AsyncMock(return_value={"amount": "12.5", "decimals": 6})
        with (
            patch("sniper_live_engine.fetch_signature_status", new=AsyncMock(return_value={
                "confirmationStatus": "confirmed", "err": None,
            })),
            patch("sniper_live_engine.get_wallet_token_balance", new=balance),
        ):
            allowed = await _verified_retryable_exit_balance(request, "order-confirmed", MINT)
        self.assertFalse(allowed)
        balance.assert_not_awaited()

    async def test_signed_failed_sell_retry_holds_processed_or_rpc_inconclusive(self):
        signature = "1" * 88

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_exit_retry_allowed":
                return True
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "publicKey": "11111111111111111111111111111111",
                    "orderStatus": "failed",
                    "signature": signature,
                }
            raise AssertionError(path)

        balance = AsyncMock(return_value={"amount": "12.5", "decimals": 6})
        with patch("sniper_live_engine.fetch_signature_status", new=AsyncMock(return_value={
            "confirmationStatus": "processed", "err": None,
        })), patch("sniper_live_engine.get_wallet_token_balance", new=balance):
            self.assertFalse(await _verified_retryable_exit_balance(request, "order-2", MINT))
        balance.assert_not_awaited()

        with (
            patch("sniper_live_engine.fetch_signature_status", new=AsyncMock(return_value=None)),
            patch("sniper_live_engine._solana_rpc_call", new=AsyncMock(side_effect=RuntimeError("quorum unavailable"))),
            patch("sniper_live_engine.get_wallet_token_balance", new=balance),
        ):
            self.assertFalse(await _verified_retryable_exit_balance(request, "order-2", MINT))
        balance.assert_not_awaited()

    async def test_retry_preflight_fails_closed_when_signature_field_missing(self):
        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_exit_retry_allowed":
                return True
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "publicKey": "11111111111111111111111111111111",
                    "orderStatus": "failed",
                }
            raise AssertionError(path)

        balance = AsyncMock(return_value={"amount": "12.5", "decimals": 6})
        with patch("sniper_live_engine.get_wallet_token_balance", new=balance):
            self.assertFalse(await _verified_retryable_exit_balance(request, "order-3", MINT))
        balance.assert_not_awaited()

    def setUp(self):
        self.vertical_guard_patch = patch("sniper_live_engine._live_vertical_reversal_guard", new=AsyncMock(return_value="allow"))
        self.vertical_guard_patch.start()
        self.addCleanup(self.vertical_guard_patch.stop)

    async def test_live_entry_wake_event_returns_early_and_clears_signal(self):
        wake = asyncio.Event()
        wake.set()
        woke = await _wait_for_live_entry_wake(wake, 5.0)
        self.assertTrue(woke)
        self.assertFalse(wake.is_set())

    async def test_live_entry_wake_event_keeps_timeout_polling_fallback(self):
        wake = asyncio.Event()
        woke = await _wait_for_live_entry_wake(wake, 0.01)
        self.assertFalse(woke)

    async def test_live_exit_wake_event_returns_early_and_clears_signal(self):
        from sniper_live_engine import _wait_for_live_exit_wake

        wake = asyncio.Event()
        wake.set()
        woke = await _wait_for_live_exit_wake(wake, 5.0)
        self.assertTrue(woke)
        self.assertFalse(wake.is_set())

    async def test_live_exit_wake_event_keeps_timeout_polling_fallback(self):
        from sniper_live_engine import _wait_for_live_exit_wake

        wake = asyncio.Event()
        woke = await _wait_for_live_exit_wake(wake, 0.01)
        self.assertFalse(woke)

    async def test_live_entry_and_emergency_sell_use_distinct_priorities(self):
        priorities = []

        @asynccontextmanager
        async def priority_context(priority):
            priorities.append(priority)
            yield

        async def fake_request(*args, **kwargs):
            return None

        fake_request.priority_context = priority_context
        with patch("sniper_live_engine.process_live_entry_candidates", new=AsyncMock(return_value={"submitted": 0})) as entry:
            await _run_priority_live_entry_candidates(fake_request, include_dex=True)
            entry.assert_awaited_once_with(fake_request, include_dex=True)

        with patch("sniper_live_engine._submit_live_sell_in_chunks", new=AsyncMock(return_value={"status": "confirmed"})) as sell:
            result = await _run_priority_live_sell(
                fake_request, emergency=True, telegram_id=1, position_id="p", mint=MINT,
                initial_quantity=Decimal("1"),
            )
            self.assertEqual(result["status"], "confirmed")
            sell.assert_awaited_once()

        with patch("sniper_live_engine._submit_live_sell_in_chunks", new=AsyncMock(return_value={"status": "confirmed"})) as sell:
            await _run_priority_live_sell(
                fake_request, emergency=False, telegram_id=1, position_id="p", mint=MINT,
                initial_quantity=Decimal("1"),
            )
            sell.assert_awaited_once()

        self.assertEqual(priorities, ["buy", "emergency_sell", "sell"])

    def test_live_candidate_batch_ranks_attributed_profitability_before_limit(self):
        # PumpPortal has a better realized attributed baseline than the broad
        # GMGN family, so its candidates must move ahead before the batch limit.
        rows = [{"mint": "gmgn-family", "source_keys": ["telegram:gmgn"]}]
        rows.extend(
            {"mint": f"pumpportal-{i}", "source_keys": ["launch:pumpportal"]}
            for i in range(25)
        )
        snapshot = {"source_scores": {"gmgn_featured_signal": [-5, 100], "launch:pumpportal": [2, 50]}}
        with patch.dict("sniper_live_engine._LIVE_PROFITABILITY_CACHE",
                        {0: (time.monotonic()+60, snapshot)}, clear=True):
            selected = _select_live_entry_candidates(rows, limit=20)
        self.assertEqual(len(selected), 20)
        self.assertEqual(
            [row["mint"] for row in selected],
            [f"pumpportal-{i}" for i in range(20)],
        )

    def test_live_entry_worker_logs_empty_sweeps_periodically(self):
        source = Path("sniper_live_engine.py").read_text(encoding="utf-8")
        self.assertIn("last_sweep_log_at = 0.0", source)
        self.assertIn("submitted=%s confirmed=%s", source)

    def test_shared_live_sweep_suppresses_ordinary_pump_but_keeps_boost(self):
        source = Path("sniper_live_engine.py").read_text(encoding="utf-8")
        self.assertIn('pump_rows = [r for r in rows if r.get("execution_route") == "boost_listing"]', source)
        self.assertIn("Dedicated Pre-Launch and First Launch workers submit", source)
        self.assertIn('prefetched_rows=[row]', source)

    def test_live_health_failure_cache_is_short_and_workers_back_off(self):
        source = Path("sniper_live_engine.py").read_text(encoding="utf-8")
        self.assertEqual(_LIVE_DB_HEALTH_FAILURE_TTL_SECONDS, 5.0)
        self.assertIn('await asyncio.sleep(30.0)', source)
        self.assertIn('SNIPER_LIVE_ENTRY_INTERVAL_SECONDS", "5.0"', source)
        self.assertIn('SNIPER_LIVE_EXIT_INTERVAL_SECONDS", "5.0"', source)
        self.assertIn("supabase timeout backoff active", source)

    def test_stop_loss_trigger_reserves_execution_drift(self):
        self.assertAlmostEqual(_effective_stop_loss_trigger_pct(15.0, 300), 12.5)
        self.assertAlmostEqual(_effective_stop_loss_trigger_pct(15.0, 100), 14.0)
        self.assertAlmostEqual(_effective_stop_loss_trigger_pct(5.0, 300), 4.0)
        self.assertAlmostEqual(_effective_stop_loss_trigger_pct(15.0, 0), 15.0)
    def test_sell_provider_rate_limit_sets_provider_wide_cooldown(self):
        key = "shrine"
        _LIVE_SELL_PROVIDER_COOLDOWNS.pop(key, None)
        self.assertFalse(_live_sell_provider_rate_limited(key))
        _record_live_sell_provider_rate_limit(key)
        try:
            self.assertTrue(_live_sell_provider_rate_limited(key))
        finally:
            _LIVE_SELL_PROVIDER_COOLDOWNS.pop(key, None)

    def test_default_live_sell_chunk_limit_allows_a_whole_position_preflight(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(_configured_live_sell_chunk_limit(), Decimal("100000000"))

    def test_live_sell_chunk_limit_accepts_large_chunks_but_respects_order_bound(self):
        with patch.dict("os.environ", {"SNIPER_LIVE_SELL_CHUNK_TOKENS": "250000000"}):
            self.assertEqual(_configured_live_sell_chunk_limit(), Decimal("250000000"))
        with patch.dict("os.environ", {"SNIPER_LIVE_SELL_CHUNK_TOKENS": "1000000000"}):
            with self.assertRaisesRegex(RuntimeError, "invalid_live_sell_chunk_configuration"):
                _configured_live_sell_chunk_limit()

    def test_untradeable_sell_preflight_cooldown_suppresses_repeated_attempts(self):
        self.assertEqual(LIVE_SELL_PREFLIGHT_COOLDOWN_SECONDS, 15)
        key = (7, MINT)
        _LIVE_SELL_PREFLIGHT_COOLDOWNS[key] = time.monotonic() + 60
        try:
            self.assertTrue(_live_sell_preflight_cooldown_active(7, MINT))
            _LIVE_SELL_PREFLIGHT_COOLDOWNS[key] = time.monotonic() - 1
            self.assertFalse(_live_sell_preflight_cooldown_active(7, MINT))
        finally:
            _LIVE_SELL_PREFLIGHT_COOLDOWNS.pop(key, None)


    async def test_sell_preflight_halves_amount_after_pump_6024(self):
        requests = []
        simulated = []

        async def request(method, path, payload=None):
            requests.append((path, payload))
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": "60000", "decimals": 6}

        async def simulator(**kwargs):
            simulated.append(kwargs["amount"])
            if len(simulated) == 1:
                return {"ok": False, "error": {"InstructionError": [2, {"Custom": 6024}]}, "logs": ["custom program error: 0x1788"]}
            return {"ok": True, "error": None, "logs": []}

        with patch.dict("os.environ", {"SNIPER_LIVE_SELL_CHUNK_TOKENS": "60000"}), \
             patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker):
            chunk, unit, pool = await _prepare_safe_live_sell_chunk(
                request, telegram_id=7, mint=MINT, remaining=Decimal("60000"), simulator=simulator,
            )

        self.assertEqual(chunk, Decimal("30000.000000"))
        self.assertEqual(unit, Decimal("0.000001"))
        self.assertEqual(pool, "auto")
        self.assertEqual(simulated, [60000.0, 30000.0])


    async def test_sell_preflight_falls_back_to_pumpswap_after_6024(self):
        simulated = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": "60000", "decimals": 6}

        async def simulator(**kwargs):
            simulated.append((kwargs["pool"], kwargs["amount"]))
            if kwargs["pool"] == "auto":
                return {"ok": False, "error": {"InstructionError": [2, {"Custom": 6024}]}, "logs": ["custom program error: 0x1788"]}
            if kwargs["pool"] == "raydium":
                return {"ok": True, "error": None, "logs": []}
            return {"ok": False, "error": "pool unavailable", "logs": []}

        with patch.dict("os.environ", {"SNIPER_LIVE_SELL_CHUNK_TOKENS": "60000"}), \
             patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker):
            chunk, unit, pool = await _prepare_safe_live_sell_chunk(
                request, telegram_id=9, mint=MINT, remaining=Decimal("60000"), simulator=simulator,
            )

        self.assertEqual(chunk, Decimal("60000.000000"))
        self.assertEqual(unit, Decimal("0.000001"))
        self.assertEqual(pool, "raydium")
        self.assertEqual(simulated, [("auto", 60000.0), ("auto", 30000.0), ("auto", 15000.0), ("auto", 7500.0), ("auto", 3750.0), ("auto", 1875.0), ("auto", 937.5), ("auto", 468.75), ("pump", 60000.0), ("pump", 30000.0), ("pump", 15000.0), ("pump", 7500.0), ("pump-amm", 60000.0), ("pump-amm", 30000.0), ("pump-amm", 15000.0), ("pump-amm", 7500.0), ("raydium", 60000.0)])



    async def test_sell_preflight_falls_back_to_jupiter_after_pump_6024(self):
        simulated = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": "60000", "decimals": 6}

        async def simulator(**kwargs):
            pool = kwargs["pool"]
            simulated.append(pool)
            if pool == "auto":
                return {"ok": False, "error": {"InstructionError": [2, {"Custom": 6024}]}, "logs": ["custom program error: 0x1788"]}
            if pool == "jupiter":
                return {"ok": True, "error": None, "logs": [], "router": "metis"}
            return {"ok": False, "error": "route unavailable", "logs": []}

        with patch.dict("os.environ", {"SNIPER_LIVE_SELL_CHUNK_TOKENS": "60000"}), \
             patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker):
            chunk, unit, pool = await _prepare_safe_live_sell_chunk(
                request, telegram_id=11, mint=MINT, remaining=Decimal("60000"), simulator=simulator,
            )

        self.assertEqual(chunk, Decimal("60000.000000"))
        self.assertEqual(unit, Decimal("0.000001"))
        self.assertEqual(pool, "jupiter")
        self.assertEqual(simulated[-1], "jupiter")

    async def test_live_sell_position_lock_serializes_same_wallet_mint(self):
        first_lock = _live_sell_position_lock(77, MINT)
        second_lock = _live_sell_position_lock(77, MINT)
        other_mint_lock = _live_sell_position_lock(77, "AnotherMint")
        self.assertIs(first_lock, second_lock)
        self.assertIsNot(first_lock, other_mint_lock)

        events = []

        async def first():
            async with first_lock:
                events.append("first-start")
                await asyncio.sleep(0.01)
                events.append("first-end")

        async def second():
            await asyncio.sleep(0.001)
            async with second_lock:
                events.append("second")

        await asyncio.gather(first(), second())
        self.assertEqual(events, ["first-start", "first-end", "second"])

    async def test_sell_preflight_resizes_directly_from_real_reserve_ratio(self):
        simulated = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": "10000", "decimals": 0}

        async def simulator(**kwargs):
            amount = Decimal(str(kwargs["amount"]))
            simulated.append(amount)
            if amount == Decimal("10000"):
                return {
                    "ok": False, "error": {"InstructionError": [3, {"Custom": 6024}]},
                    "logs": ["custom program error: 0x1788"],
                    "reserve_bound": {
                        "expected_out_lamports": "1000000",
                        "real_quote_reserves_lamports": "100000",
                    },
                }
            return {"ok": True, "error": None, "logs": [], "expectedOut": "80000"}

        with patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker):
            chunk, unit, pool = await _prepare_safe_live_sell_chunk(
                request, telegram_id=16, mint=MINT, remaining=Decimal("10000"), simulator=simulator,
            )

        self.assertEqual(chunk, Decimal("800.000000"))
        self.assertEqual(pool, "auto")
        self.assertEqual(simulated, [Decimal("10000"), Decimal("800.000000")])

    async def test_sell_tiny_reserve_skips_venue_but_independent_route_still_works(self):
        simulated = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            return {"publicKey": "11111111111111111111111111111111",
                    "status": "active", "custodyMode": "managed"}

        async def balance_checker(public_key, mint):
            return {"amount": "10000", "decimals": 0}

        for reserve in ("0", "24"):
            simulated.clear()
            async def simulator(**kwargs):
                simulated.append(kwargs["pool"])
                if kwargs["pool"] == "jupiter":
                    return {"ok": True, "expectedOut": "80000"}
                if kwargs["pool"] == "shrine":
                    return {"ok": False, "error": {"InstructionError": [3, {"Custom": 6024}]},
                            "reserve_bound": {"expected_out_lamports": "1000000",
                                              "real_quote_reserves_lamports": reserve}}
                raise ValueError("route unavailable")

            with patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker):
                chunk, _, pool = await _prepare_safe_live_sell_chunk(
                    request, telegram_id=16, mint=MINT, remaining=Decimal("10000"), simulator=simulator)
            self.assertEqual(pool, "jupiter")
            self.assertEqual(chunk, Decimal("10000"))
            self.assertEqual(simulated, ["auto", "pump", "pump-amm", "raydium", "shrine", "jupiter"])

    async def test_sell_preflight_bisects_between_pump_overflow_and_slippage_floor(self):
        simulated = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": "10000", "decimals": 6}

        async def simulator(**kwargs):
            amount = kwargs["amount"]
            simulated.append(amount)
            if amount >= 1250:
                return {"ok": False, "error": {"InstructionError": [2, {"Custom": 6024}]}, "logs": ["custom program error: 0x1788"]}
            if amount < 900:
                return {"ok": False, "error": {"InstructionError": [2, {"Custom": 6003}]}, "logs": ["TooLittleSolReceived"]}
            return {"ok": True, "error": None, "logs": []}

        with patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker):
            chunk, unit, pool = await _prepare_safe_live_sell_chunk(
                request, telegram_id=14, mint=MINT, remaining=Decimal("10000"), simulator=simulator,
                expected_exit_sol=Decimal("0.0001"),
            )

        self.assertEqual(chunk, Decimal("937.500000"))
        self.assertEqual(unit, Decimal("0.000001"))
        self.assertEqual(pool, "auto")
        self.assertEqual(simulated, [10000.0, 5000.0, 2500.0, 1250.0, 625.0, 937.5])

    async def test_sell_preflight_rejects_chunk_when_proceeds_do_not_cover_network_fee(self):
        async def request(method, path, payload=None):
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": "10000", "decimals": 6}

        async def simulator(**kwargs):
            return {"ok": True, "error": None, "logs": [], "expectedOut": "1000"}

        with patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker):
            with self.assertRaisesRegex(RuntimeError, "live_sell_below_fee_floor"):
                await _prepare_safe_live_sell_chunk(
                    request, telegram_id=15, mint=MINT, remaining=Decimal("10000"),
                    simulator=simulator, expected_exit_sol=Decimal("0.000001"),
                )

    async def test_sell_preflight_falls_back_to_shrine_after_auto_route_error(self):
        simulated = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": "60000", "decimals": 6}

        async def simulator(**kwargs):
            pool = kwargs["pool"]
            simulated.append(pool)
            if pool == "auto":
                return {"ok": False, "error": "automatic route unavailable", "logs": []}
            if pool == "shrine":
                return {"ok": True, "error": None, "logs": [], "router": "shrine"}
            return {"ok": False, "error": "route unavailable", "logs": []}

        with patch.dict("os.environ", {"SNIPER_LIVE_SELL_CHUNK_TOKENS": "60000"}), \
             patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker):
            chunk, unit, pool = await _prepare_safe_live_sell_chunk(
                request, telegram_id=13, mint=MINT, remaining=Decimal("60000"), simulator=simulator,
            )

        self.assertEqual(chunk, Decimal("60000.000000"))
        self.assertEqual(unit, Decimal("0.000001"))
        self.assertEqual(pool, "shrine")
        self.assertIn("shrine", simulated)

    async def test_shrine_pool_hint_retries_same_amount_with_explicit_pool_address(self):
        simulated = []
        pool_address = "E99MCEjnmt5wUQsxVMqwcaJhLdhvfL8yymFQW1"

        async def request(method, path, payload=None):
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": "6208.755170", "decimals": 6}

        async def simulator(**kwargs):
            pool, amount = kwargs["pool"], kwargs["amount"]
            simulated.append((pool, amount))
            if pool == "shrine":
                raise RuntimeError("shrine_order_this_coin_trades_in_the_pool_" + pool_address)
            if pool == pool_address:
                return {"ok": True, "error": None, "logs": [], "router": "shrine"}
            raise RuntimeError("route unavailable")

        with patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker):
            chunk, unit, selected_pool = await _prepare_safe_live_sell_chunk(
                request, telegram_id=13, mint=MINT, remaining=Decimal("6208.755170"), simulator=simulator,
            )

        self.assertEqual(chunk, Decimal("6208.755170"))
        self.assertEqual(unit, Decimal("0.000001"))
        self.assertEqual(selected_pool, "shrine:" + pool_address)
        self.assertIn((pool_address, 6208.75517), simulated)
        self.assertNotIn((pool_address, 3104.377585), simulated)

    async def test_sell_preflight_retries_jupiter_with_smaller_unsigned_lot(self):
        simulated = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": "60000", "decimals": 6}

        async def simulator(**kwargs):
            pool, amount = kwargs["pool"], kwargs["amount"]
            simulated.append((pool, amount))
            if pool == "auto":
                return {"ok": False, "error": {"InstructionError": [2, {"Custom": 6024}]}, "logs": ["custom program error: 0x1788"]}
            if pool == "jupiter" and amount == 30000.0:
                return {"ok": True, "error": None, "logs": [], "router": "metis"}
            if pool == "jupiter":
                raise RuntimeError("jupiter_order_http_400")
            return {"ok": False, "error": "route unavailable", "logs": []}

        with patch.dict("os.environ", {"SNIPER_LIVE_SELL_CHUNK_TOKENS": "60000"}), \
             patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker):
            chunk, unit, pool = await _prepare_safe_live_sell_chunk(
                request, telegram_id=12, mint=MINT, remaining=Decimal("60000"), simulator=simulator,
            )

        self.assertEqual(chunk, Decimal("30000.000000"))
        self.assertEqual(unit, Decimal("0.000001"))
        self.assertEqual(pool, "jupiter")
        self.assertEqual([amount for route, amount in simulated if route == "jupiter"], [60000.0, 30000.0])

    async def test_sell_preflight_continues_after_pool_specific_build_error(self):
        simulated = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": "60000", "decimals": 6}

        async def simulator(**kwargs):
            simulated.append(kwargs["pool"])
            if kwargs["pool"] == "auto":
                return {"ok": False, "error": {"InstructionError": [2, {"Custom": 6024}]}, "logs": ["custom program error: 0x1788"]}
            if kwargs["pool"] == "pump":
                raise RuntimeError("HTTP 400: no PumpSwap pool for this mint")
            if kwargs["pool"] == "raydium":
                return {"ok": True, "error": None, "logs": []}
            return {"ok": False, "error": "pool unavailable", "logs": []}

        with patch.dict("os.environ", {"SNIPER_LIVE_SELL_CHUNK_TOKENS": "60000"}), \
             patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker):
            chunk, unit, pool = await _prepare_safe_live_sell_chunk(
                request, telegram_id=10, mint=MINT, remaining=Decimal("60000"), simulator=simulator,
            )

        self.assertEqual(chunk, Decimal("60000.000000"))
        self.assertEqual(unit, Decimal("0.000001"))
        self.assertEqual(pool, "raydium")
        self.assertEqual(simulated, ["auto"] * 8 + ["pump"] + ["pump-amm"] * 4 + ["raydium"])

    async def test_sell_preflight_halves_amount_after_amount_sensitive_simulation_error(self):
        requests = []
        simulated = []

        async def request(method, path, payload=None):
            requests.append((path, payload))
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": "60000", "decimals": 6}

        async def simulator(**kwargs):
            simulated.append(kwargs["amount"])
            if len(simulated) == 1:
                return {"ok": False, "error": "transaction simulation failed: compute budget exceeded", "logs": ["custom error"]}
            return {"ok": True, "error": None, "logs": []}

        with patch.dict("os.environ", {"SNIPER_LIVE_SELL_CHUNK_TOKENS": "60000"}), \
             patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker):
            chunk, unit, pool = await _prepare_safe_live_sell_chunk(
                request, telegram_id=8, mint=MINT, remaining=Decimal("60000"), simulator=simulator,
            )

        self.assertEqual(chunk, Decimal("30000.000000"))
        self.assertEqual(unit, Decimal("0.000001"))
        self.assertEqual(pool, "auto")
        self.assertEqual(simulated, [60000.0, 30000.0])

    async def test_database_readiness_requires_all_entry_migrations(self):
        async def request(method, path, payload=None):
            self.assertEqual(path, "rpc/sniper_live_engine_health")
            return {"ready": False, "checks": {
                name: name not in {"entry_buy_count_filter", "entry_social_filter"}
                for name in LIVE_ENTRY_DATABASE_CHECKS
            }}
        missing = await _live_database_missing_checks(request, LIVE_ENTRY_DATABASE_CHECKS)
        self.assertEqual(missing, ["entry_buy_count_filter", "entry_social_filter"])

    async def test_exit_readiness_does_not_depend_on_entry_filters(self):
        async def request(method, path, payload=None):
            return {"ready": False, "checks": {
                name: name not in {"entry_buy_count_filter", "entry_social_filter"}
                for name in (*LIVE_ENTRY_DATABASE_CHECKS, *LIVE_EXIT_DATABASE_CHECKS)
            }}
        missing = await _live_database_missing_checks(request, LIVE_EXIT_DATABASE_CHECKS)
        self.assertEqual(missing, [])

    async def test_live_health_probe_is_shared_across_entry_and_exit_workers(self):
        calls = 0

        async def request(method, path, payload=None):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0)
            all_checks = set(LIVE_ENTRY_DATABASE_CHECKS) | set(LIVE_EXIT_DATABASE_CHECKS)
            return {"ready": True, "checks": {name: True for name in all_checks}}

        entry_missing, exit_missing = await asyncio.gather(
            _live_database_missing_checks(request, LIVE_ENTRY_DATABASE_CHECKS),
            _live_database_missing_checks(request, LIVE_EXIT_DATABASE_CHECKS),
        )
        self.assertEqual(entry_missing, [])
        self.assertEqual(exit_missing, [])
        self.assertEqual(calls, 1)

    async def test_failed_live_health_probe_is_shared_and_briefly_cached(self):
        calls = 0

        async def request(method, path, payload=None):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0)
            raise TimeoutError("simulated Supabase timeout")

        with self.assertRaises(LiveDatabaseHealthUnavailable):
            await asyncio.gather(
                _live_database_missing_checks(request, LIVE_ENTRY_DATABASE_CHECKS),
                _live_database_missing_checks(request, LIVE_EXIT_DATABASE_CHECKS),
            )
        self.assertEqual(calls, 1)
        with self.assertRaises(LiveDatabaseHealthUnavailable):
            await _live_database_missing_checks(request, LIVE_ENTRY_DATABASE_CHECKS)
        self.assertEqual(calls, 1)

    async def test_live_entry_worker_stays_locked_when_migrations_are_missing(self):
        state = {}
        async def request(method, path, payload=None):
            self.assertEqual(path, "rpc/sniper_live_engine_health")
            return {"ready": False, "checks": {}}
        with patch("sniper_live_engine.live_execution_ready", return_value=True), \
             patch("sniper_live_engine.live_execution_enabled", return_value=True), \
             patch("sniper_live_engine.asyncio.sleep", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await live_entry_worker(request, state)
        self.assertEqual(state["liveEntryStatus"], "locked_database_migrations")
        self.assertTrue(state["liveEntryMissingDatabaseChecks"])

    async def test_live_exit_worker_pauses_when_health_probe_is_unavailable(self):
        state = {}

        async def request(method, path, payload=None):
            self.assertEqual(path, "rpc/sniper_live_engine_health")
            raise TimeoutError("simulated PostgREST queue timeout")

        with patch("sniper_live_engine.live_execution_ready", return_value=True), \
             patch("sniper_live_engine.live_execution_enabled", return_value=True), \
             patch("sniper_live_engine._wait_for_live_exit_wake", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await live_exit_worker(request, state)

        self.assertEqual(state["liveExitStatus"], "paused_database_unavailable")
        self.assertEqual(state["liveExitLastError"], "LiveDatabaseHealthUnavailable")
        self.assertNotEqual(state["liveExitStatus"], "locked_database_migrations")

    async def test_live_exit_worker_requires_exit_migration_but_not_entry_filters(self):
        state = {}
        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_engine_health":
                checks = {name: True for name in LIVE_EXIT_DATABASE_CHECKS}
                checks.update({"entry_buy_count_filter": False, "entry_social_filter": False})
                return {"ready": False, "checks": checks}
            if path == "rpc/sniper_live_auto_exit_positions":
                return []
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            raise AssertionError(path)
        with patch("sniper_live_engine.live_execution_ready", return_value=True), \
             patch("sniper_live_engine.live_execution_enabled", return_value=True), \
             patch("sniper_live_engine._wait_for_live_exit_wake", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await live_exit_worker(request, state)
        self.assertEqual(state["liveExitStatus"], "active")
        self.assertEqual(state["liveExitMissingDatabaseChecks"], [])

    async def test_entry_sweep_does_not_submit_candidates_when_auto_sniper_paused(self):
        calls = []
        async def request(method, path, payload=None):
            raise AssertionError("paused sweep must not fetch candidates")
        async def submit_order(**kwargs):
            calls.append(kwargs)
            return {"status": "confirmed"}
        paused = asyncio.Event()
        rows = [{
            "telegram_id": 7, "mint": MINT,
            "launch_at": "2026-11-28T19:59:00+00:00",
            "max_trade_sol": 0.02,
            "entry_at": datetime.now(timezone.utc).isoformat(),
        }]
        result = await process_live_entry_candidates(
            request, submit_order=submit_order, prefetched_rows=rows,
            launch_enabled=paused,
        )
        self.assertEqual(result["checked"], 0)
        self.assertEqual(result["submitted"], 0)
        self.assertEqual(calls, [])

    async def test_source_aware_candidate_provenance_is_forwarded_to_live_order(self):
        calls = []
        async def submit_order(**kwargs):
            calls.append(kwargs)
            return {"status": "confirmed"}
        rows = [{
            "telegram_id": 7, "mint": MINT,
            "launch_at": datetime.now(timezone.utc).isoformat(),
            "entry_at": datetime.now(timezone.utc).isoformat(),
            "max_trade_sol": 0.002, "max_slippage_bps": 300,
            "execution_route": "jupiter",
            "source_keys": ["dex_latest_boost", "telegram:gmgn"],
            "source_details": {"telegram:gmgn": {"event_id": "evt-1"}},
        }]
        with patch("sniper_live_engine.LP_GUARD.check", return_value="locked"):
            result = await process_live_entry_candidates(
                lambda *args, **kwargs: asyncio.sleep(0, result=[]),
                submit_order=submit_order, prefetched_rows=rows, include_dex=True,
            )
        self.assertEqual(result["confirmed"], 1)
        self.assertEqual(calls[0]["source_attribution"]["source_keys"], ["dex_latest_boost", "telegram:gmgn"])
        self.assertEqual(calls[0]["source_attribution"]["source_details"]["telegram:gmgn"]["event_id"], "evt-1")
        self.assertEqual(calls[0]["source_attribution"]["source_status"], "attributed")
        self.assertEqual(calls[0]["source_attribution"]["strategy"], "dex")

    async def test_lp_filter_uses_locked_fast_pass_and_one_second_check_for_other_statuses(self):
        request = AsyncMock(side_effect=AssertionError("no extra candidate requests"))
        for route in ("jupiter", "boost_listing"):
            for first_status, second_status, allowed, expected_calls in (
                ("locked", "unlocked", True, 1),
                ("unlocked", "locked", False, 1),
                ("pending", "unlocked", False, 2),
                ("pending", "unknown", True, 2),
                ("unverified", "pending", True, 2),
            ):
                submit = AsyncMock(return_value={"status": "confirmed"})
                rows = [{"telegram_id": 7, "mint": MINT,
                         "launch_at": NOW.isoformat(), "entry_at": datetime.now(timezone.utc).isoformat(),
                         "max_trade_sol": 0.002, "execution_route": route}]
                with patch("sniper_live_engine.LP_GUARD.check", side_effect=[first_status, second_status]) as check, \
                     patch("sniper_live_engine.LP_GUARD.wait_for_pending", new=AsyncMock()) as wait:
                    result = await process_live_entry_candidates(
                        request, submit_order=submit, include_dex=True, prefetched_rows=rows)
                self.assertEqual(wait.await_count, int(first_status not in {"locked", "unlocked"}))
                self.assertEqual(result["lp_checked"], 1)
                self.assertEqual(result["lp_second_checked"], int(first_status not in {"locked", "unlocked"}))
                self.assertEqual(result["confirmed"], int(allowed), (route, first_status, second_status))
                self.assertEqual(submit.await_count, int(allowed))
                self.assertEqual(check.call_count, expected_calls)
                self.assertEqual(result["lp_unlocked"], int(not allowed))
        request.assert_not_awaited()

    async def test_lp_second_check_wait_budget_is_shared_across_candidate_sweep(self):
        rows = [
            {"telegram_id": 7, "mint": MINT, "launch_at": NOW.isoformat(),
             "entry_at": datetime.now(timezone.utc).isoformat(),
             "max_trade_sol": 0.002, "execution_route": "boost_listing"},
            {"telegram_id": 8, "mint": MINT + "2", "launch_at": NOW.isoformat(),
             "entry_at": datetime.now(timezone.utc).isoformat(),
             "max_trade_sol": 0.002, "execution_route": "boost_listing"},
        ]
        submit = AsyncMock(return_value={"status": "confirmed"})
        waits = []
        async def wait_for_pending(mint, *, timeout):
            waits.append((mint, timeout))
            await asyncio.sleep(0.01)  # Simulate provider time passing within the shared budget.
            return "pending"
        with patch("sniper_live_engine.LP_GUARD.check", side_effect=["pending", "unknown", "pending", "unknown"]), \
             patch("sniper_live_engine.LP_GUARD.wait_for_pending", side_effect=wait_for_pending):
            result = await process_live_entry_candidates(
                AsyncMock(), submit_order=submit, include_dex=True, prefetched_rows=rows)
        self.assertEqual(result["confirmed"], 2)
        self.assertEqual(result["lp_second_checked"], 2)
        self.assertEqual(len(waits), 2)
        self.assertGreater(waits[0][1], 3.0)
        self.assertLess(waits[1][1], waits[0][1])
        self.assertLessEqual(waits[1][1], 3.2)

    async def test_pumpfun_mint_bypasses_both_lp_checks(self):
        request = AsyncMock(side_effect=AssertionError("no extra candidate requests"))
        submit = AsyncMock(return_value={"status": "confirmed"})
        rows = [{
            "telegram_id": 7, "mint": PUMPFUN_MINT,
            "launch_at": NOW.isoformat(),
            "entry_at": datetime.now(timezone.utc).isoformat(),
            "max_trade_sol": 0.002, "execution_route": "boost_listing",
        }]
        with patch("sniper_live_engine.LP_GUARD.check") as check:
            result = await process_live_entry_candidates(
                request, submit_order=submit, include_dex=True, prefetched_rows=rows)
        self.assertEqual(result["confirmed"], 1)
        self.assertEqual(submit.await_count, 1)
        check.assert_not_called()
        self.assertEqual(submit.await_args.kwargs["pool"], "boost_listing")

    async def test_non_pumpfun_mint_on_pump_route_still_checks_lp_guard(self):
        request = AsyncMock(side_effect=AssertionError("no extra candidate requests"))
        submit = AsyncMock(return_value={"status": "confirmed"})
        rows = [{"telegram_id": 7, "mint": MINT,
                 "launch_at": NOW.isoformat(), "entry_at": datetime.now(timezone.utc).isoformat(),
                 "max_trade_sol": 0.002, "execution_route": "pump"}]
        with patch("sniper_live_engine.LP_GUARD.check", return_value="locked") as check:
            result = await process_live_entry_candidates(
                request, submit_order=submit, include_dex=True, prefetched_rows=rows)
        self.assertEqual(result["confirmed"], 1)
        check.assert_called_once_with(MINT)

    async def test_boost_listing_candidate_uses_discovery_freshness_and_jupiter_route(self):
        calls = []
        launch_at = datetime.now(timezone.utc).isoformat()
        async def request(method, path, payload=None):
            return [{
                "telegram_id": 7, "mint": MINT,
                "launch_at": launch_at,
                "entry_at": (datetime.now(timezone.utc) - timedelta(seconds=90)).isoformat(),
                "max_trade_sol": 0.002, "max_slippage_bps": 300,
                "execution_route": "boost_listing",
                "entry_price_sol": None,
            }]
        async def submit_order(**kwargs):
            calls.append(kwargs)
            return {"status": "confirmed"}
        with patch("sniper_live_engine.LP_GUARD.check", return_value="locked"):
            result = await process_live_entry_candidates(
                request, submit_order=submit_order, include_dex=True,
            )
        expected_id, legacy_id = _boost_listing_order_ids(7, MINT, launch_at, 0.002)
        self.assertEqual(result["confirmed"], 1)
        self.assertEqual(calls[0]["pool"], "boost_listing")
        self.assertEqual(calls[0]["client_order_id"], expected_id)
        self.assertEqual(calls[0]["boost_legacy_client_order_id"], legacy_id)
        self.assertIsNone(calls[0]["entry_reference_price_sol"])
        self.assertEqual(calls[0]["source_attribution"]["source_keys"], [])
        self.assertEqual(calls[0]["source_attribution"]["source_status"], "candidate_rpc_source_missing")

    async def test_entry_candidates_use_deterministic_order_id(self):
        calls = []
        async def request(method, path, payload=None):
            self.assertEqual(path, "rpc/sniper_live_entry_candidates")
            return [{
                "telegram_id": 7, "mint": MINT, "launch_at": "2026-11-28T19:59:00+00:00",
                "max_trade_sol": 0.02, "max_slippage_bps": 300, "entry_at": datetime.now(timezone.utc).isoformat(),
                "entry_price_sol": "0.000000031",
            }]
        async def submit_order(**kwargs):
            calls.append(kwargs)
            return {"status": "confirmed"}
        first = await process_live_entry_candidates(request, submit_order=submit_order)
        second = await process_live_entry_candidates(request, submit_order=submit_order)
        self.assertEqual(first["confirmed"], 1)
        self.assertEqual(second["confirmed"], 1)
        self.assertEqual(calls[0]["client_order_id"], calls[1]["client_order_id"])
        self.assertEqual(calls[0]["side"], "buy")
        self.assertEqual(calls[0]["amount"], 0.02)
        self.assertEqual(calls[0]["entry_reference_price_sol"], "0.000000031")

    async def test_entry_sweep_reports_candidate_age_and_total_latency(self):
        calls = []
        async def request(method, path, payload=None):
            return [{
                "telegram_id": 7, "mint": MINT,
                "launch_at": "2026-11-28T19:59:00+00:00",
                "max_trade_sol": 0.02, "max_slippage_bps": 300,
                "entry_at": datetime.now(timezone.utc).isoformat(),
            }]
        async def submit_order(**kwargs):
            calls.append(kwargs)
            return {"status": "confirmed"}
        result = await process_live_entry_candidates(request, submit_order=submit_order)
        self.assertEqual(result["confirmed"], 1)
        self.assertEqual(result["candidate_age_max_ms"] >= 0, True)
        self.assertEqual(result["candidate_age_avg_ms"] >= 0, True)
        self.assertGreaterEqual(result["sweep_ms"], 0)

    async def test_entry_candidates_do_not_require_external_liquidity_lookup(self):
        calls = []
        async def request(method, path, payload=None):
            return [{
                "telegram_id": 7, "mint": MINT, "launch_at": "2026-11-28T19:59:00+00:00",
                "max_trade_sol": 0.02, "max_slippage_bps": 300, "entry_at": datetime.now(timezone.utc).isoformat(),
            }]
        async def submit_order(**kwargs):
            calls.append(kwargs)
            return {"status": "confirmed"}
        result = await process_live_entry_candidates(request, submit_order=submit_order)
        self.assertEqual(result["confirmed"], 1)
        self.assertEqual(result["checked"], 1)
        self.assertEqual(len(calls), 1)

    async def test_entry_rechecks_freshness_and_capacity_per_user(self):
        now = datetime.now(timezone.utc)
        calls = []
        rows = [
            {"telegram_id": user, "mint": MINT, "launch_at": str(index),
             "entry_at": (now - timedelta(seconds=age)).isoformat(), "max_trade_sol": .02}
            for index, (user, age) in enumerate(((1, 0), (1, 0), (2, 26), (3, 0)))
        ]

        async def request(*args, **kwargs):
            return rows

        async def submit_order(**kwargs):
            calls.append(kwargs["telegram_id"])
            if kwargs["telegram_id"] == 1:
                raise RuntimeError("live_max_open_positions_reached")
            return {"status": "confirmed"}

        result = await process_live_entry_candidates(request, submit_order=submit_order)
        self.assertEqual(calls, [1, 3])
        self.assertEqual(result["stale"], 1)
        self.assertEqual(result["capacity_skips"], 2)
        self.assertEqual(result["confirmed"], 1)

    async def test_entry_keeps_first_buy_priority_and_rejects_old_latest_ticks(self):
        now = datetime.now(timezone.utc)
        calls = []
        rows = [
            {"telegram_id": 7, "mint": mint, "launch_at": mint,
             "entry_at": (now - timedelta(seconds=age)).isoformat(), "max_trade_sol": .005}
            for mint, age in (("older", 24), ("first_market_buy_priority", 3), ("freshest_tick", 1), ("stale", 16))
        ]

        async def request(*args, **kwargs):
            return rows

        async def submit_order(**kwargs):
            calls.append(kwargs["mint"])
            return {"status": "confirmed"}

        result = await process_live_entry_candidates(request, submit_order=submit_order)
        self.assertEqual(calls, ["first_market_buy_priority", "freshest_tick"])
        self.assertEqual(result["confirmed"], 2)
        self.assertEqual(result["stale"], 2)

    async def test_entry_skips_reversed_signal_and_continues_without_worker_error(self):
        now = datetime.now(timezone.utc)
        async def request(*args, **kwargs):
            return [{"telegram_id": 7, "mint": MINT, "launch_at": str(i),
                     "entry_at": now.isoformat(), "max_trade_sol": .005}
                    for i in range(3)]
        calls = []
        async def submit_order(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise RuntimeError("live_entry_signal_stale_or_reversed")
            if len(calls) == 2:
                raise RuntimeError("live_entry_sell_pressure")
            return {"status": "confirmed"}
        result = await process_live_entry_candidates(request, submit_order=submit_order)
        self.assertEqual(result["signal_skips"], 2)
        self.assertEqual(result["errors"], 0)
        self.assertEqual(result["confirmed"], 1)

    async def test_entry_failure_logs_safe_reason_without_untrusted_error_text(self):
        now = datetime.now(timezone.utc)
        async def request(*args, **kwargs):
            return [{"telegram_id": 7, "mint": MINT, "launch_at": str(i),
                     "entry_at": now.isoformat(), "max_trade_sol": .005}
                    for i in range(2)]
        calls = []
        async def submit_order(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise RuntimeError("pump_curve_non_sol_quote_unsupported")
            raise RuntimeError("secret-do-not-log")
        with self.assertLogs("zombcash.sniper.live_engine", level="WARNING") as captured:
            result = await process_live_entry_candidates(request, submit_order=submit_order)
        self.assertEqual(result["errors"], 2)
        joined = " ".join(captured.output)
        self.assertIn("pump_curve_non_sol_quote_unsupported", joined)
        self.assertNotIn("secret-do-not-log", joined)

    async def test_daily_loss_gate_does_not_repeat_other_candidates_for_same_user(self):
        now = datetime.now(timezone.utc)
        calls = []
        async def request(*args, **kwargs):
            return [{"telegram_id": user, "mint": MINT, "launch_at": str(i),
                    "entry_at": now.isoformat(), "max_trade_sol": .005}
                    for i,user in enumerate((1,1,2))]
        async def submit_order(**kwargs):
            calls.append(kwargs["telegram_id"])
            if kwargs["telegram_id"] == 1:
                raise RuntimeError("live_daily_loss_limit_reached")
            return {"status": "confirmed"}
        result = await process_live_entry_candidates(request, submit_order=submit_order)
        self.assertEqual(calls, [1,2])
        self.assertEqual(result["risk_skips"], 2)
        self.assertEqual(result["confirmed"], 1)

    async def test_active_snapshot_is_used_for_both_automatic_position_reads(self):
        paths = []
        row = {"position_id": "p", "telegram_id": 7, "mint": MINT,
               "quantity": "1000", "net_pnl_pct": "-30", "take_profit_pct": "12",
               "stop_loss_pct": "20", "last_mark_at": NOW.isoformat()}
        async def request(method, path, payload=None):
            paths.append(path)
            if path == "rpc/sniper_live_auto_exit_positions":
                return [row]
            return []
        result = await process_live_exit_positions(
            request, submit_order=AsyncMock(return_value={"status":"confirmed"}), now=NOW,
            position_snapshot_rpc="rpc/sniper_live_auto_exit_positions")
        self.assertEqual(paths.count("rpc/sniper_live_auto_exit_positions"),2)
        self.assertNotIn("rpc/sniper_live_open_positions_v3",paths)
        self.assertEqual(result["triggered"],1)

    async def test_manual_close_sells_only_owned_quantity_after_fresh_preflight(self):
        calls = []
        position_id = "11111111-1111-4111-8111-111111111111"
        current_quantity = Decimal("1234.5")
        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_open_positions_v3":
                return [] if current_quantity <= 0 else [{
                    "position_id": position_id, "telegram_id": 7, "mint": MINT,
                    "quantity": str(current_quantity), "last_exit_order_id": None,
                }]
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)
        async def balance_checker(public_key, mint):
            return {"amount": "1234.5", "decimals": 6}
        async def simulator(**kwargs):
            self.assertEqual(kwargs["amount"], 1234.5)
            return {"ok": True, "error": None, "logs": []}
        async def submit_order(**kwargs):
            nonlocal current_quantity
            calls.append(kwargs)
            current_quantity -= Decimal(str(kwargs["amount"]))
            return {"status": "confirmed", "fillApplied": True, "orderId": "22222222-2222-4222-8222-222222222222"}
        async def confirmed_chain_balance(*args, **kwargs):
            return current_quantity
        with (
            patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker),
            patch("sniper_live_engine._verified_confirmed_sell_wallet_balance",
                  new=confirmed_chain_balance),
        ):
            result = await manual_close_live_position(
                request, telegram_id=7, position_id=position_id,
                submit_order=submit_order, simulate_sell=simulator,
            )
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(calls[0]["mint"], MINT)
        self.assertEqual(calls[0]["side"], "sell")
        self.assertEqual(calls[0]["amount"], 1234.5)
        self.assertEqual(calls[0]["telegram_id"], 7)
        self.assertTrue(calls[0]["allow_manual_exit"])

    async def test_manual_close_splits_large_position_into_simulated_confirmed_chunks(self):
        position_id = "11111111-1111-4111-8111-111111111111"
        current_quantity = Decimal("130000")
        submitted = []
        simulated = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_open_positions_v3":
                return [] if current_quantity <= 0 else [{
                    "position_id": position_id, "telegram_id": 7, "mint": MINT,
                    "quantity": str(current_quantity), "last_exit_order_id": None,
                }]
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": str(current_quantity), "decimals": 6}

        async def simulator(**kwargs):
            simulated.append(kwargs["amount"])
            return {"ok": True, "error": None, "logs": []}

        async def submit_order(**kwargs):
            nonlocal current_quantity
            submitted.append(kwargs)
            current_quantity -= Decimal(str(kwargs["amount"]))
            return {"status": "confirmed", "fillApplied": True, "orderId": str(len(submitted))}

        async def confirmed_chain_balance(*args, **kwargs):
            return current_quantity
        with (
            patch.dict("os.environ", {"SNIPER_LIVE_SELL_CHUNK_TOKENS": "60000"}),
            patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker),
            patch("sniper_live_engine._verified_confirmed_sell_wallet_balance",
                  new=confirmed_chain_balance),
        ):
            result = await manual_close_live_position(
                request, telegram_id=7, position_id=position_id,
                submit_order=submit_order, simulate_sell=simulator,
            )

        self.assertEqual(result["status"], "confirmed")
        self.assertTrue(result["closed"])
        self.assertEqual([round(x["amount"]) for x in submitted], [60000, 60000, 10000])
        self.assertEqual(simulated, [60000.0, 60000.0, 10000.0])
        self.assertEqual(current_quantity, 0)

    async def test_manual_close_rejects_position_owned_by_another_user(self):
        async def request(method, path, payload=None):
            return [{
                "position_id": "11111111-1111-4111-8111-111111111111",
                "telegram_id": 8, "mint": MINT, "quantity": "1000",
            }]
        async def submit_order(**kwargs):
            raise AssertionError("must not submit a sell for another user's position")
        with self.assertRaises(LookupError):
            await manual_close_live_position(
                request, telegram_id=7,
                position_id="11111111-1111-4111-8111-111111111111",
                submit_order=submit_order,
            )

    async def test_manual_close_respects_pending_exit_and_retry_cooldown(self):
        calls = []
        async def request(method, path, payload=None):
            calls.append((path, payload))
            if path == "rpc/sniper_live_open_positions_v3":
                return [{
                    "position_id": "11111111-1111-4111-8111-111111111111",
                    "telegram_id": 7, "mint": MINT, "quantity": "1000",
                    "last_exit_order_id": "22222222-2222-4222-8222-222222222222",
                }]
            if path == "rpc/sniper_live_exit_retry_allowed":
                return False
            if path == "rpc/sniper_live_manual_exit_retry_allowed":
                return False
            raise AssertionError(path)
        async def submit_order(**kwargs):
            raise AssertionError("must not duplicate an active exit")
        with self.assertRaisesRegex(RuntimeError, "live_exit_already_pending_or_cooldown"):
            await manual_close_live_position(
                request, telegram_id=7,
                position_id="11111111-1111-4111-8111-111111111111",
                submit_order=submit_order,
            )
        retry_call = next(item for item in calls if item[0] == "rpc/sniper_live_exit_retry_allowed")
        self.assertEqual(retry_call[1], {"p_order_id": "22222222-2222-4222-8222-222222222222", "p_cooldown_seconds": 300})

    async def test_manual_close_allows_explicit_unsigned_6024_retry_after_database_approval(self):
        calls = []
        position_id = "11111111-1111-4111-8111-111111111111"
        async def request(method, path, payload=None):
            calls.append((path, payload))
            if path == "rpc/sniper_live_open_positions_v3":
                return [{
                    "position_id": position_id, "telegram_id": 7, "mint": MINT,
                    "quantity": "1000", "last_exit_order_id": "22222222-2222-4222-8222-222222222222",
                }]
            if path == "rpc/sniper_live_exit_retry_allowed":
                return False
            if path == "rpc/sniper_live_manual_exit_retry_allowed":
                self.assertEqual(payload, {"p_telegram_id": 7, "p_position_id": position_id})
                return True
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "publicKey": "11111111111111111111111111111111",
                    "orderStatus": "failed", "signature": None,
                }
            raise AssertionError(path)
        async def submit_order(**kwargs):
            self.assertTrue(kwargs["allow_manual_exit"])
            return {"status": "confirmed", "orderId": "33333333-3333-4333-8333-333333333333"}
        with (
            patch("sniper_live_engine.get_wallet_token_balance", new=AsyncMock(return_value={"amount": "1000"})),
            patch("sniper_live_engine._run_priority_live_sell", new=AsyncMock(return_value={"status": "confirmed"})) as run,
        ):
            result = await manual_close_live_position(
                request, telegram_id=7, position_id=position_id, submit_order=submit_order,
            )
        self.assertEqual(result["status"], "confirmed")
        run.assert_awaited_once()
        self.assertIn("rpc/sniper_live_manual_exit_retry_allowed", [path for path, _ in calls])

    async def test_manual_close_blocks_signed_sell_if_chain_confirms_success(self):
        position_id = "11111111-1111-4111-8111-111111111111"
        signature = "1" * 88

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_open_positions_v3":
                return [{
                    "position_id": position_id, "telegram_id": 7, "mint": MINT,
                    "quantity": "1000", "last_exit_order_id": "22222222-2222-4222-8222-222222222222",
                }]
            if path == "rpc/sniper_live_exit_retry_allowed":
                return True
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "publicKey": "11111111111111111111111111111111",
                    "orderStatus": "failed", "signature": signature,
                }
            raise AssertionError(path)

        balance = AsyncMock(return_value={"amount": "1000"})
        with patch("sniper_live_engine.fetch_signature_status", new=AsyncMock(return_value={
            "confirmationStatus": "confirmed", "err": None,
        })), patch("sniper_live_engine.get_wallet_token_balance", new=balance):
            with patch("sniper_live_engine._run_priority_live_sell", new=AsyncMock()) as run:
                with self.assertRaisesRegex(RuntimeError, "live_exit_signature_or_balance_unverified"):
                    await manual_close_live_position(
                        request, telegram_id=7, position_id=position_id,
                        submit_order=AsyncMock(),
                    )
        balance.assert_not_awaited()
        run.assert_not_awaited()

    async def test_manual_close_records_failed_sell_for_retry_cooldown(self):
        calls = []
        position_id = "11111111-1111-4111-8111-111111111111"
        order_id = "22222222-2222-4222-8222-222222222222"
        async def request(method, path, payload=None):
            calls.append((path, payload))
            if path == "rpc/sniper_live_open_positions_v3":
                return [{
                    "position_id": position_id, "telegram_id": 7, "mint": MINT,
                    "quantity": "1000", "last_exit_order_id": None,
                }]
            if path == "rpc/sniper_live_position_note_exit_attempt":
                self.assertEqual(payload, {"p_position_id": position_id, "p_order_id": order_id})
                return True
            raise AssertionError(path)
        async def submit_order(**kwargs):
            return {"status": "failed", "orderId": order_id}
        result = await manual_close_live_position(
            request, telegram_id=7, position_id=position_id, submit_order=submit_order,
        )
        self.assertEqual(result["status"], "failed")
        self.assertIn("rpc/sniper_live_position_note_exit_attempt", [item[0] for item in calls])

    async def test_exit_worker_triggers_full_exit_after_trailing_pullback(self):
        calls = []
        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            self.assertEqual(path, "rpc/sniper_live_open_positions_v3")
            return [{
                "position_id": "11111111-1111-4111-8111-111111111111",
                "telegram_id": 7, "mint": MINT, "quantity": "1000",
                "net_pnl_pct": "34", "take_profit_pct": "12", "stop_loss_pct": "20",
                "peak_net_pnl_pct": "42", "trailing_distance_pct": "8",
                "idle_exit_seconds": 3600, "last_mark_at": NOW.isoformat(),
                "last_movement_at": (NOW - timedelta(minutes=1)).isoformat(),
                "last_exit_order_id": None,
            }]
        async def submit_order(**kwargs):
            calls.append(kwargs)
            return {"status": "confirmed"}
        result = await process_live_exit_positions(request, submit_order=submit_order, now=NOW)
        self.assertEqual(result["triggered"], 1)
        self.assertEqual(calls[0]["side"], "sell")
        self.assertEqual(calls[0]["amount"], 1000.0)

    async def test_automatic_exit_splits_large_position_into_safe_chunks(self):
        position_id = "11111111-1111-4111-8111-111111111111"
        current_quantity = Decimal("130000")
        submitted = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            if path == "rpc/sniper_live_open_positions_v3":
                return [] if current_quantity <= 0 else [{
                    "position_id": position_id, "telegram_id": 7, "mint": MINT,
                    "quantity": str(current_quantity), "net_pnl_pct": "-30",
                    "take_profit_pct": "12", "stop_loss_pct": "20",
                    "peak_net_pnl_pct": "0", "trailing_distance_pct": "8",
                    "idle_exit_seconds": 3600, "last_mark_at": NOW.isoformat(),
                    "last_exit_order_id": None,
                }]
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": str(current_quantity), "decimals": 6}

        async def simulator(**kwargs):
            return {"ok": True, "error": None, "logs": []}

        async def submit_order(**kwargs):
            nonlocal current_quantity
            submitted.append(kwargs)
            current_quantity -= Decimal(str(kwargs["amount"]))
            return {"status": "confirmed", "fillApplied": True, "orderId": str(len(submitted))}

        with patch.dict("os.environ", {"SNIPER_LIVE_SELL_CHUNK_TOKENS": "60000"}), \
             patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker):
            result = await process_live_exit_positions(
                request, submit_order=submit_order, now=NOW, simulate_sell=simulator,
            )

        self.assertEqual(result["triggered"], 1)
        self.assertEqual([round(x["amount"]) for x in submitted], [60000, 60000, 10000])
        self.assertEqual(current_quantity, 0)

    async def test_expired_unsigned_unknown_exit_stays_blocked_without_chain_proof(self):
        _EXPIRED_UNKNOWN_SELL_MINT_CHECKS.pop((7, MINT), None)
        position_id = "11111111-1111-4111-8111-111111111111"
        old_order_id = "22222222-2222-4222-8222-222222222222"
        current_quantity = Decimal("130000")
        submitted = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            if path == "rpc/sniper_live_open_positions_v3":
                return [] if current_quantity <= 0 else [{
                    "position_id": position_id, "telegram_id": 7, "mint": MINT,
                    "quantity": str(current_quantity), "net_pnl_pct": "5",
                    "take_profit_pct": "12", "stop_loss_pct": "20",
                    "peak_net_pnl_pct": "5", "trailing_distance_pct": "8",
                    "idle_exit_seconds": 3600, "last_mark_at": NOW.isoformat(),
                    "last_exit_order_id": None,
                }]
            if path == "rpc/sniper_live_unknown_orders":
                return [{
                    "order_id": old_order_id, "side": "sell", "mint": MINT,
                    "telegram_id": 7,
                    "created_at": (NOW - timedelta(minutes=10)).isoformat(),
                }]
            if path == "rpc/sniper_live_order_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "orderStatus": "failed", "signature": None}
            if path == "rpc/sniper_live_order_transition":
                return {"status": "failed"}
            if path == "rpc/sniper_live_exit_retry_allowed":
                return True
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": str(current_quantity), "decimals": 6}

        async def simulator(**kwargs):
            return {"ok": True, "error": None, "logs": []}

        async def submit_order(**kwargs):
            nonlocal current_quantity
            submitted.append(kwargs)
            current_quantity -= Decimal(str(kwargs["amount"]))
            return {"status": "confirmed", "fillApplied": True, "orderId": str(len(submitted))}

        with patch.dict("os.environ", {"SNIPER_LIVE_SELL_CHUNK_TOKENS": "60000"}), \
             patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker):
            result = await process_live_exit_positions(
                request, submit_order=submit_order, now=NOW, simulate_sell=simulator,
                unknown_sell_orders=[{
                    "order_id": old_order_id, "telegram_id": 7, "mint": MINT,
                    "side": "sell", "created_at": (NOW - timedelta(minutes=10)).isoformat(),
                    "signature": None,
                }],
            )

        self.assertEqual(result["triggered"], 0)
        self.assertEqual(submitted, [])
        self.assertEqual(current_quantity, Decimal("130000"))

    async def test_expired_unknown_exit_uses_db_retry_gate_without_reconciliation_list(self):
        position_id = "11111111-1111-4111-8111-111111111111"
        old_order_id = "22222222-2222-4222-8222-222222222222"
        current_quantity = Decimal("130000")
        submitted = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            if path == "rpc/sniper_live_open_positions_v3":
                return [] if current_quantity <= 0 else [{
                    "position_id": position_id, "telegram_id": 7, "mint": MINT,
                    "quantity": str(current_quantity), "net_pnl_pct": "5",
                    "take_profit_pct": "12", "stop_loss_pct": "20",
                    "peak_net_pnl_pct": "5", "trailing_distance_pct": "8",
                    "idle_exit_seconds": 3600, "last_mark_at": NOW.isoformat(),
                    "last_exit_order_id": old_order_id,
                }]
            if path == "rpc/sniper_live_exit_retry_allowed":
                return True
            if path == "rpc/sniper_live_order_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "orderStatus": "failed", "signature": None}
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": str(current_quantity), "decimals": 6}

        async def simulator(**kwargs):
            return {"ok": True, "error": None, "logs": []}

        async def submit_order(**kwargs):
            nonlocal current_quantity
            submitted.append(kwargs)
            current_quantity -= Decimal(str(kwargs["amount"]))
            return {"status": "confirmed", "fillApplied": True, "orderId": str(len(submitted))}

        with patch.dict("os.environ", {"SNIPER_LIVE_SELL_CHUNK_TOKENS": "60000"}), \
             patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker):
            result = await process_live_exit_positions(
                request, submit_order=submit_order, now=NOW, simulate_sell=simulator,
            )

        self.assertEqual(result["triggered"], 1)
        self.assertEqual([round(x["amount"]) for x in submitted], [60000, 60000, 10000])
        self.assertEqual(current_quantity, 0)

    async def test_auto_exit_keeps_unsigned_unknown_sell_blocked_when_position_link_missing(self):
        position_id = "11111111-1111-4111-8111-111111111111"
        old_order_id = "22222222-2222-4222-8222-222222222222"
        current_quantity = Decimal("130000")
        submitted = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            if path == "rpc/sniper_live_open_positions_v3":
                return [] if current_quantity <= 0 else [{
                    "position_id": position_id, "telegram_id": 7, "mint": MINT,
                    "quantity": str(current_quantity), "net_pnl_pct": "5",
                    "take_profit_pct": "12", "stop_loss_pct": "20",
                    "peak_net_pnl_pct": "5", "trailing_distance_pct": "8",
                    "idle_exit_seconds": 3600, "last_mark_at": NOW.isoformat(),
                    "last_exit_order_id": None,
                }]
            if path == "rpc/sniper_live_exit_retry_allowed":
                return True
            if path == "rpc/sniper_live_order_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "orderStatus": "failed", "signature": None}
            if path == "rpc/sniper_live_order_transition":
                return {"status": "failed"}
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": str(current_quantity), "decimals": 6}

        async def simulator(**kwargs):
            return {"ok": True, "error": None, "logs": []}

        async def submit_order(**kwargs):
            nonlocal current_quantity
            submitted.append(kwargs)
            current_quantity -= Decimal(str(kwargs["amount"]))
            return {"status": "confirmed", "fillApplied": True, "orderId": str(len(submitted))}

        unknown_orders = [{
            "order_id": old_order_id, "telegram_id": 7, "mint": MINT,
            "side": "sell", "created_at": (NOW - timedelta(minutes=10)).isoformat(),
            "signature": None,
        }]
        with patch.dict("os.environ", {"SNIPER_LIVE_SELL_CHUNK_TOKENS": "60000"}), \
             patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker):
            result = await process_live_exit_positions(
                request, submit_order=submit_order, now=NOW,
                simulate_sell=simulator, unknown_sell_orders=unknown_orders,
            )

        self.assertEqual(result["triggered"], 0)
        self.assertEqual(submitted, [])
        self.assertEqual(current_quantity, Decimal("130000"))

    async def test_locked_6024_exit_does_not_bypass_gate_via_a_distinct_unknown_order(self):
        failed_6024_order_id = "33333333-3333-4333-8333-333333333333"
        expired_unknown_order_id = "22222222-2222-4222-8222-222222222222"
        current_quantity = Decimal("130000")
        submitted = []
        transitioned = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            if path == "rpc/sniper_live_open_positions_v3":
                return [{
                    "position_id": "11111111-1111-4111-8111-111111111111",
                    "telegram_id": 7, "mint": MINT, "quantity": str(current_quantity),
                    "net_pnl_pct": "-30", "take_profit_pct": "12", "stop_loss_pct": "20",
                    "peak_net_pnl_pct": "0", "trailing_distance_pct": "8",
                    "idle_exit_seconds": 3600, "last_mark_at": NOW.isoformat(),
                    "last_exit_order_id": failed_6024_order_id,
                }]
            if path == "rpc/sniper_live_exit_retry_allowed":
                return payload["p_order_id"] == expired_unknown_order_id
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "publicKey": "11111111111111111111111111111111",
                    "orderStatus": "unknown", "signature": None,
                }
            if path == "rpc/sniper_live_order_transition":
                transitioned.append(payload)
                return {"status": "failed"}
            if path == "rpc/sniper_live_unknown_orders":
                return []
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": str(current_quantity), "decimals": 6}

        async def submit_order(**kwargs):
            submitted.append(kwargs)
            return {"status": "confirmed", "fillApplied": True}

        unknown_orders = [{
            "order_id": expired_unknown_order_id, "telegram_id": 7, "mint": MINT,
            "side": "sell", "created_at": (NOW - timedelta(minutes=10)).isoformat(),
            "signature": None,
        }]
        with patch.dict("os.environ", {"SNIPER_LIVE_SELL_CHUNK_TOKENS": "60000"}), \
             patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker):
            result = await process_live_exit_positions(
                request, submit_order=submit_order, now=NOW,
                unknown_sell_orders=unknown_orders,
            )

        self.assertEqual(result["triggered"], 0)
        self.assertEqual(submitted, [])
        self.assertEqual(transitioned, [])

    async def test_expired_unsigned_unknown_sell_is_not_cleared_before_chunked_close(self):
        position_id = "11111111-1111-4111-8111-111111111111"
        expired_unknown_order_id = "22222222-2222-4222-8222-222222222222"
        current_quantity = Decimal("130000")
        submitted = []
        transitioned = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            if path == "rpc/sniper_live_open_positions_v3":
                return [] if current_quantity <= 0 else [{
                    "position_id": position_id, "telegram_id": 7, "mint": MINT,
                    "quantity": str(current_quantity), "net_pnl_pct": "-30",
                    "take_profit_pct": "12", "stop_loss_pct": "20",
                    "peak_net_pnl_pct": "0", "trailing_distance_pct": "8",
                    "idle_exit_seconds": 3600, "last_mark_at": NOW.isoformat(),
                    "last_exit_order_id": expired_unknown_order_id,
                }]
            if path == "rpc/sniper_live_exit_retry_allowed":
                return True
            if path == "rpc/sniper_live_order_wallet_get":
                return {"publicKey": "11111111111111111111111111111111"}
            if path == "rpc/sniper_live_order_transition":
                transitioned.append(payload)
                return {"status": "failed"}
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": str(current_quantity), "decimals": 6}

        async def simulator(**kwargs):
            return {"ok": True, "error": None, "logs": []}

        async def submit_order(**kwargs):
            nonlocal current_quantity
            submitted.append(kwargs)
            current_quantity -= Decimal(str(kwargs["amount"]))
            return {"status": "confirmed", "fillApplied": True, "orderId": str(len(submitted))}

        unknown_orders = [{
            "order_id": expired_unknown_order_id, "telegram_id": 7, "mint": MINT,
            "side": "sell", "created_at": (NOW - timedelta(minutes=10)).isoformat(),
            "signature": None,
        }]
        with patch.dict("os.environ", {"SNIPER_LIVE_SELL_CHUNK_TOKENS": "60000"}), \
             patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker):
            result = await process_live_exit_positions(
                request, submit_order=submit_order, now=NOW,
                simulate_sell=simulator, unknown_sell_orders=unknown_orders,
            )

        self.assertEqual(result["triggered"], 0)
        self.assertEqual(transitioned, [])
        self.assertEqual(submitted, [])
        self.assertEqual(current_quantity, Decimal("130000"))

    async def test_expired_signed_unknown_sell_is_cleared_only_when_chain_has_no_transaction(self):
        position_id = "11111111-1111-4111-8111-111111111111"
        expired_order_id = "22222222-2222-4222-8222-222222222222"
        current_quantity = Decimal("130000")
        submitted = []
        transitioned = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            if path == "rpc/sniper_live_open_positions_v3":
                return [] if current_quantity <= 0 else [{
                    "position_id": position_id, "telegram_id": 7, "mint": MINT,
                    "quantity": str(current_quantity), "net_pnl_pct": "-30",
                    "take_profit_pct": "12", "stop_loss_pct": "20",
                    "peak_net_pnl_pct": "0", "trailing_distance_pct": "8",
                    "idle_exit_seconds": 3600, "last_mark_at": NOW.isoformat(),
                    "last_exit_order_id": expired_order_id,
                }]
            if path == "rpc/sniper_live_sell_blocked_mints":
                return []
            if path == "rpc/sniper_live_position_exit_stages":
                return []
            if path == "rpc/sniper_live_unknown_orders":
                return unknown_orders
            if path == "rpc/sniper_live_exit_retry_allowed":
                return True
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "publicKey": "11111111111111111111111111111111",
                    "orderStatus": "unknown", "signature": "1" * 88,
                }
            if path == "rpc/sniper_live_order_transition":
                transitioned.append(payload)
                return {"status": "failed"}
            if path == "rpc/sniper_user_settings_get":
                return {"max_slippage_bps": 300}
            if path == "rpc/sniper_wallet_get":
                return {"publicKey": "11111111111111111111111111111111", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def balance_checker(public_key, mint):
            return {"amount": str(current_quantity), "decimals": 6}

        async def simulator(**kwargs):
            return {"ok": True, "error": None, "logs": []}

        async def submit_order(**kwargs):
            nonlocal current_quantity
            submitted.append(kwargs)
            current_quantity -= Decimal(str(kwargs["amount"]))
            return {"status": "confirmed", "fillApplied": True, "orderId": str(len(submitted))}

        unknown_orders = [{
            "order_id": expired_order_id, "telegram_id": 7, "mint": MINT,
            "side": "sell", "created_at": (NOW - timedelta(minutes=10)).isoformat(),
            "signature": "1" * 88,
        }]
        with patch.dict("os.environ", {"SNIPER_LIVE_SELL_CHUNK_TOKENS": "60000"}), \
             patch("sniper_live_engine.get_wallet_token_balance", new=balance_checker), \
             patch("sniper_live_engine.fetch_signature_status", new=AsyncMock(return_value=None)), \
             patch("sniper_live_engine._solana_rpc_call", new=AsyncMock(return_value=None)):
            result = await process_live_exit_positions(
                request, submit_order=submit_order, now=NOW,
                simulate_sell=simulator, unknown_sell_orders=unknown_orders,
            )

        self.assertEqual(result["triggered"], 1)
        self.assertEqual(transitioned[0]["p_order_id"], expired_order_id)
        self.assertEqual(transitioned[0]["p_status"], "failed")
        self.assertEqual([round(x["amount"]) for x in submitted], [60000, 60000, 10000])
        self.assertEqual(current_quantity, 0)

    async def test_exit_worker_records_failed_order_and_waits_for_retry_cooldown(self):
        calls = []
        async def request(method, path, payload=None):
            calls.append((path, payload))
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            if path == "rpc/sniper_live_open_positions_v3":
                return [{
                    "position_id": "11111111-1111-4111-8111-111111111111",
                    "telegram_id": 7, "mint": MINT, "quantity": "1000",
                    "net_pnl_pct": "34", "take_profit_pct": "12", "stop_loss_pct": "20",
                    "peak_net_pnl_pct": "42", "trailing_distance_pct": "8",
                    "idle_exit_seconds": 3600, "last_mark_at": NOW.isoformat(),
                    "last_exit_order_id": None,
                }]
            if path == "rpc/sniper_live_position_note_exit_attempt":
                self.assertEqual(payload, {
                    "p_position_id": "11111111-1111-4111-8111-111111111111",
                    "p_order_id": "22222222-2222-4222-8222-222222222222",
                })
                return True
            raise AssertionError(path)

        async def submit_order(**kwargs):
            return {"status": "failed", "orderId": "22222222-2222-4222-8222-222222222222"}

        result = await process_live_exit_positions(request, submit_order=submit_order, now=NOW)
        self.assertEqual(result["triggered"], 1)
        self.assertIn("rpc/sniper_live_position_note_exit_attempt", [call[0] for call in calls])

    async def test_exit_worker_waits_for_failed_order_cooldown(self):
        calls = []
        async def request(method, path, payload=None):
            calls.append((path, payload))
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            if path == "rpc/sniper_live_open_positions_v3":
                return [{
                    "position_id": "11111111-1111-4111-8111-111111111111",
                    "telegram_id": 7, "mint": MINT, "quantity": "1000",
                    "net_pnl_pct": "34", "take_profit_pct": "12", "stop_loss_pct": "20",
                    "peak_net_pnl_pct": "42", "trailing_distance_pct": "8",
                    "idle_exit_seconds": 3600, "last_mark_at": NOW.isoformat(),
                    "last_exit_order_id": "22222222-2222-4222-8222-222222222222",
                }]
            if path == "rpc/sniper_live_exit_retry_allowed":
                return False
            raise AssertionError(path)

        async def submit_order(**kwargs):
            raise AssertionError("failed exit must respect its cooldown")

        result = await process_live_exit_positions(request, submit_order=submit_order, now=NOW)
        self.assertEqual(result["triggered"], 0)
        retry_call = next(item for item in calls if isinstance(item, tuple) and item[0] == "rpc/sniper_live_exit_retry_allowed")
        self.assertEqual(retry_call[1], {"p_order_id": "22222222-2222-4222-8222-222222222222", "p_cooldown_seconds": 300})

    async def test_exit_worker_sells_immediately_when_net_take_profit_is_reached(self):
        calls = []
        async def request(method, path, payload=None):
            if path in {"rpc/sniper_live_sell_blocked_mints", "rpc/sniper_live_flash_dump_mints"}:
                return []
            if path == "rpc/sniper_live_open_positions_v3":
                return [{
                    "position_id": "11111111-1111-4111-8111-111111111111",
                    "telegram_id": 7, "mint": MINT, "quantity": "1000",
                    "net_pnl_pct": "42", "take_profit_pct": "12", "stop_loss_pct": "15",
                    "peak_net_pnl_pct": "42", "trailing_distance_pct": "8",
                    "idle_exit_seconds": 3600, "last_mark_at": NOW.isoformat(),
                    "last_movement_at": (NOW - timedelta(minutes=1)).isoformat(),
                    "last_exit_order_id": None,
                }]
            raise AssertionError(path)
        async def submit_order(**kwargs):
            calls.append(kwargs)
            return {"status": "confirmed"}
        result = await process_live_exit_positions(request, submit_order=submit_order, now=NOW)
        self.assertEqual(result["triggered"], 1)
        self.assertEqual(len(calls), 1)

    async def test_exit_worker_locks_profit_after_fast_peak_reverses(self):
        calls = []
        async def request(method, path, payload=None):
            if path in {"rpc/sniper_live_sell_blocked_mints", "rpc/sniper_live_flash_dump_mints"}:
                return []
            if path == "rpc/sniper_live_open_positions_v3":
                return [{
                    "position_id": "11111111-1111-4111-8111-111111111111",
                    "telegram_id": 7, "mint": MINT, "quantity": "1000",
                    "net_pnl_pct": "6.5", "take_profit_pct": "12", "stop_loss_pct": "15",
                    "peak_net_pnl_pct": "12", "trailing_distance_pct": "8",
                    "idle_exit_seconds": 3600, "last_mark_at": NOW.isoformat(),
                    "last_movement_at": (NOW - timedelta(minutes=1)).isoformat(),
                    "last_exit_order_id": None,
                }]
            raise AssertionError(path)
        async def submit_order(**kwargs):
            calls.append(kwargs)
            return {"status": "confirmed"}
        result = await process_live_exit_positions(request, submit_order=submit_order, now=NOW)
        self.assertEqual(result["triggered"], 1)
        self.assertEqual(calls[0]["side"], "sell")
        self.assertEqual(calls[0]["amount"], 1000.0)

    async def test_exit_worker_does_not_trigger_profit_lock_above_floor(self):
        calls = []
        async def request(method, path, payload=None):
            if path in {"rpc/sniper_live_sell_blocked_mints", "rpc/sniper_live_flash_dump_mints"}:
                return []
            if path == "rpc/sniper_live_open_positions_v3":
                return [{
                    "position_id": "11111111-1111-4111-8111-111111111111",
                    "telegram_id": 7, "mint": MINT, "quantity": "1000",
                    "net_pnl_pct": "8", "take_profit_pct": "12", "stop_loss_pct": "15",
                    "peak_net_pnl_pct": "12", "trailing_distance_pct": "8",
                    "idle_exit_seconds": 3600, "last_mark_at": NOW.isoformat(),
                    "last_movement_at": (NOW - timedelta(minutes=1)).isoformat(),
                    "last_exit_order_id": None,
                }]
            raise AssertionError(path)
        async def submit_order(**kwargs):
            calls.append(kwargs)
            return {"status": "confirmed"}
        result = await process_live_exit_positions(request, submit_order=submit_order, now=NOW)
        self.assertEqual(result["triggered"], 0)
        self.assertEqual(calls, [])

    async def test_exit_worker_revalidates_final_runner_after_sixty_percent_peak(self):
        calls = []
        position_id = "11111111-1111-4111-8111-111111111111"
        row = {
            "position_id": position_id, "telegram_id": 7, "mint": MINT,
            "quantity": "1000", "net_pnl_pct": "51", "take_profit_pct": "12",
            "stop_loss_pct": "15", "peak_net_pnl_pct": "65", "trailing_distance_pct": "6",
            "idle_exit_seconds": 3600, "last_mark_at": NOW.isoformat(),
            "last_movement_at": (NOW - timedelta(minutes=1)).isoformat(),
            "last_exit_order_id": None,
        }

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_open_positions_v3":
                return [row]
            if path == "rpc/sniper_live_position_exit_stages":
                return [{"position_id": position_id, "exit_stage": 2}]
            return []

        async def submit_order(**kwargs):
            calls.append(kwargs)
            return {"status": "confirmed"}

        # A minor pullback from 65 to 58 stays inside the existing 13-point
        # runner trail; a fall to 51 crosses that trail and must close the runner.
        row["net_pnl_pct"] = "58"
        result = await process_live_exit_positions(request, submit_order=submit_order, now=NOW)
        self.assertEqual(result["triggered"], 0)
        self.assertEqual(calls, [])
        row["net_pnl_pct"] = "51"
        result = await process_live_exit_positions(request, submit_order=submit_order, now=NOW)
        self.assertEqual(result["triggered"], 1)
        self.assertEqual(calls[0]["amount"], 1000.0)
        self.assertEqual(calls[0]["exit_reason"], "trailing_profit_exit")

    async def test_trailing_activation_does_not_disable_stagnation_exit(self):
        calls = []
        async def request(method, path, payload=None):
            if path in {"rpc/sniper_live_auto_park_repeated_6024", "rpc/sniper_live_sell_blocked_mints"}:
                return []
            if path == "rpc/sniper_live_open_positions_v3":
                return [{
                    "position_id": "11111111-1111-4111-8111-111111111111",
                    "telegram_id": 7, "mint": MINT, "quantity": "1000",
                    "net_pnl_pct": "20", "take_profit_pct": "12", "stop_loss_pct": "15",
                    "peak_net_pnl_pct": "25", "trailing_distance_pct": "8",
                    "idle_exit_seconds": 60, "last_mark_at": NOW.isoformat(),
                    "last_movement_at": (NOW - timedelta(minutes=10)).isoformat(),
                    "last_exit_order_id": None,
                }]
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            raise AssertionError(path)
        async def submit_order(**kwargs):
            calls.append(kwargs)
            return {"status": "confirmed"}
        result = await process_live_exit_positions(request, submit_order=submit_order, now=NOW)
        self.assertEqual(result["triggered"], 1)
        self.assertEqual(calls[0]["side"], "sell")
        self.assertEqual(calls[0]["amount"], 1000.0)

    async def test_four_fresh_live_positions_precede_old_stale_recovery_with_fairness(self):
        rows = []
        for i in range(16):
            fresh = i >= 12
            rows.append({
                "position_id": f"p{i}", "telegram_id": 7, "mint": f"mint{i}",
                "quantity": "1000", "net_pnl_pct": "-30" if fresh else "0",
                "stop_loss_pct": "20", "take_profit_pct": "15",
                "last_mark_at": (NOW - timedelta(seconds=1 if fresh else 180)).isoformat(),
                "last_movement_at": (NOW - timedelta(seconds=301)).isoformat(),
                "idle_exit_seconds": 300,
            })
        calls = []
        schedule = {}

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_open_positions_v3":
                return rows
            return []

        async def submit_order(**kwargs):
            calls.append(kwargs["mint"])
            return {"status": "confirmed"}

        result = await process_live_exit_positions(request, submit_order=submit_order,
                                                   now=NOW, stale_probe_schedule=schedule)
        self.assertEqual(calls[:4], ["mint12", "mint13", "mint14", "mint15"])
        self.assertEqual(calls[4:], ["mint0", "mint1"])
        self.assertEqual(result["checked"], 16)
        self.assertEqual(result["stale_deferred"], 10)
        self.assertEqual(result["stale_probes"], 2)
        calls.clear()
        await process_live_exit_positions(request, submit_order=submit_order,
                                          now=NOW, stale_probe_schedule=schedule)
        # The next old positions are tried rather than repeatedly taking the first two.
        self.assertEqual(calls[4:], ["mint2", "mint3"])

    async def test_flash_dump_bypasses_stale_probe_budget(self):
        row = lambda i: {"position_id": f"p{i}", "telegram_id": 7, "mint": f"mint{i}",
                         "quantity": "1000", "net_pnl_pct": "0", "stop_loss_pct": "20",
                         "last_mark_at": (NOW - timedelta(seconds=500)).isoformat(),
                         "last_movement_at": (NOW - timedelta(seconds=500)).isoformat(),
                         "idle_exit_seconds": 300}
        rows = [row(i) for i in range(5)]
        calls = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_open_positions_v3":
                return rows
            if path == "rpc/sniper_live_flash_dump_mints":
                return [{"mint": "mint4"}, {"mint": "mint3"}]
            return []

        async def submit_order(**kwargs):
            calls.append(kwargs["mint"])
            return {"status": "confirmed"}
        result = await process_live_exit_positions(request, submit_order=submit_order, now=NOW)
        self.assertEqual(calls, ["mint3", "mint4", "mint0", "mint1"])
        self.assertEqual(result["stale_deferred"], 1)

    def test_live_position_route_snapshot_migration_exposes_dex_route(self):
        migration = Path("../supabase/migrations/20261219123500_sniper_live_position_execution_route.sql")
        sql = migration.read_text(encoding="utf-8").lower()
        self.assertIn("sniper_live_open_positions_v3", sql)
        self.assertIn("execution_route text", sql)
        self.assertIn("from sniper.dex_entry_orders", sql)
        self.assertIn("then 'jupiter' else 'pump'", sql)

    async def test_stagnant_signal_is_rechecked_against_fresh_movement_timestamp(self):
        row = {
            "position_id": "11111111-1111-4111-8111-111111111111",
            "telegram_id": 7, "mint": MINT, "quantity": "1000",
            "net_pnl_pct": "0", "stop_loss_pct": "60", "take_profit_pct": "12",
            "idle_exit_seconds": 60,
            "last_mark_at": NOW.isoformat(),
            "last_movement_at": (NOW - timedelta(minutes=2)).isoformat(),
            "last_exit_order_id": None,
        }
        reads = 0

        async def request(method, path, payload=None):
            nonlocal reads
            if path == "rpc/sniper_live_open_positions_v3":
                reads += 1
                if reads == 1:
                    return [row]
                return [{**row, "last_movement_at": (NOW - timedelta(seconds=10)).isoformat()}]
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            return []

        async def submit_order(**kwargs):
            self.fail("A refreshed movement timestamp must cancel the stale stagnant exit")

        result = await process_live_exit_positions(request, submit_order=submit_order, now=NOW)
        self.assertEqual(result["changed_signal"], 1)
        self.assertEqual(result["triggered"], 0)

    async def test_flash_dump_signal_is_rechecked_before_sell(self):
        row = {
            "position_id": "22222222-2222-4222-8222-222222222222",
            "telegram_id": 7, "mint": MINT, "quantity": "1000",
            "net_pnl_pct": "0", "stop_loss_pct": "60", "take_profit_pct": "12",
            "idle_exit_seconds": 3600,
            "last_mark_at": (NOW - timedelta(seconds=500)).isoformat(),
            "last_movement_at": (NOW - timedelta(seconds=500)).isoformat(),
            "last_exit_order_id": None,
        }
        flash_reads = 0

        async def request(method, path, payload=None):
            nonlocal flash_reads
            if path == "rpc/sniper_live_open_positions_v3":
                return [row]
            if path == "rpc/sniper_live_flash_dump_mints":
                flash_reads += 1
                return [{"mint": MINT}] if flash_reads == 1 else []
            return []

        async def submit_order(**kwargs):
            self.fail("A flash-dump signal that cleared must not broadcast SELL")

        result = await process_live_exit_positions(request, submit_order=submit_order, now=NOW)
        self.assertEqual(flash_reads, 2)
        self.assertEqual(result["changed_signal"], 1)
        self.assertEqual(result["triggered"], 0)

    async def test_vertical_reversal_sells_only_the_matching_jupiter_position(self):
        # Legacy broad flash is still excluded for Jupiter; the detailed
        # vertical signal is independent of current mark freshness and scoped
        # to a position, not all accounts that own the same mint.
        row = {
            "position_id": "vertical-pos", "telegram_id": 7, "mint": MINT,
            "quantity": "1000", "execution_route": "jupiter",
            "net_pnl_pct": "25", "stop_loss_pct": "70", "take_profit_pct": "12",
            "last_mark_at": (NOW - timedelta(seconds=500)).isoformat(),
            "idle_exit_seconds": 0, "last_exit_order_id": None,
        }
        other = {**row, "position_id": "different-pos", "telegram_id": 8}
        rows = [row, other]
        risk = {"mint": MINT, "position_id": "vertical-pos", "reason": "vertical_reversal"}

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_open_positions_v3":
                return rows
            if path == "rpc/sniper_live_flash_dump_mints":
                self.assertEqual(payload, {"p_details": True})
                return [risk]
            return []

        sell = AsyncMock(return_value={"status": "confirmed"})
        with patch("sniper_live_engine._run_priority_live_sell", new=sell):
            await process_live_exit_positions(request, now=NOW)
        sell.assert_awaited_once()
        self.assertEqual(sell.await_args.kwargs["position_id"], "vertical-pos")
        self.assertEqual(sell.await_args.kwargs["exit_reason"], "vertical_reversal")
        self.assertTrue(sell.await_args.kwargs["emergency"])
        self.assertTrue(sell.await_args.kwargs["prefer_jupiter"])

    async def test_detailed_flash_dump_on_jupiter_is_emergency_and_scoped(self):
        row = {"position_id": "risk-pos", "telegram_id": 7, "mint": MINT,
               "quantity": "1000", "execution_route": "jupiter", "net_pnl_pct": "0",
               "stop_loss_pct": "70", "take_profit_pct": "12", "idle_exit_seconds": 0,
               "last_mark_at": (NOW - timedelta(seconds=500)).isoformat(),
               "last_exit_order_id": None}
        other = {**row, "position_id": "unrelated-pos", "telegram_id": 8}
        reads = 0
        async def request(method, path, payload=None):
            nonlocal reads
            if path == "rpc/sniper_live_open_positions_v3":
                return [row, other]
            if path == "rpc/sniper_live_flash_dump_mints":
                self.assertEqual(payload, {"p_details": True})
                reads += 1
                return [{"mint": MINT, "position_id": "risk-pos", "reason": "flash_dump"}]
            return []
        sell = AsyncMock(return_value={"status": "confirmed"})
        with patch("sniper_live_engine._run_priority_live_sell", new=sell):
            await process_live_exit_positions(request, now=NOW)
        sell.assert_awaited_once()
        self.assertEqual(sell.await_args.kwargs["position_id"], "risk-pos")
        self.assertEqual(sell.await_args.kwargs["exit_reason"], "flash_dump")
        self.assertTrue(sell.await_args.kwargs["emergency"])
        self.assertTrue(sell.await_args.kwargs["prefer_jupiter"])
        self.assertEqual(reads, 2)

    async def test_vertical_reversal_cleared_before_lock_never_sells(self):
        row = {
            "position_id": "vertical-pos", "telegram_id": 7, "mint": MINT,
            "quantity": "1000", "execution_route": "jupiter",
            "net_pnl_pct": "20", "stop_loss_pct": "70", "take_profit_pct": "12",
            "last_mark_at": (NOW - timedelta(seconds=500)).isoformat(),
            "idle_exit_seconds": 0, "last_exit_order_id": None,
        }
        risk_reads = 0

        async def request(method, path, payload=None):
            nonlocal risk_reads
            if path == "rpc/sniper_live_open_positions_v3":
                return [row]
            if path == "rpc/sniper_live_flash_dump_mints":
                risk_reads += 1
                return [{"mint": MINT, "position_id": "vertical-pos", "reason": "vertical_reversal"}] if risk_reads == 1 else []
            return []

        sell = AsyncMock(return_value={"status": "confirmed"})
        with patch("sniper_live_engine._run_priority_live_sell", new=sell):
            result = await process_live_exit_positions(request, now=NOW)
        sell.assert_not_awaited()
        self.assertEqual(result["changed_signal"], 1)
        self.assertEqual(risk_reads, 2)

    def test_detailed_flash_dump_includes_jupiter_legacy_remains_excluded(self):
        from sniper_live_engine import _emergency_exit_reason
        row = {"position_id": "p", "mint": MINT, "execution_route": "jupiter"}
        self.assertIsNone(_emergency_exit_reason(row, {MINT}, {}))
        self.assertEqual(_emergency_exit_reason(row, set(), {"p": "flash_dump"}), "flash_dump")
        self.assertIsNone(_emergency_exit_reason(row, set(), {"other": "flash_dump"}))
        self.assertEqual(_emergency_exit_reason(row, set(), {"p": "vertical_reversal"}), "vertical_reversal")

    async def test_old_take_profit_signal_is_not_submitted_after_price_reversal(self):
        row = {"position_id": "p", "telegram_id": 7, "mint": MINT, "quantity": "1000",
               "net_pnl_pct": "25", "stop_loss_pct": "20", "take_profit_pct": "15",
               "last_mark_at": NOW.isoformat(), "idle_exit_seconds": 0}
        reads = 0

        async def request(method, path, payload=None):
            nonlocal reads
            if path == "rpc/sniper_live_open_positions_v3":
                reads += 1
                return [row if reads == 1 else {**row, "net_pnl_pct": "0"}]
            return []
        async def submit_order(**kwargs):
            self.fail("A reversed signal must not broadcast")
        result = await process_live_exit_positions(request, submit_order=submit_order, now=NOW)
        self.assertEqual(result["changed_signal"], 1)
        self.assertEqual(result["triggered"], 0)

    async def test_partial_sell_mark_is_prorated_and_invalid_refresh_is_not_closed(self):
        marks = []
        calls = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_open_positions_v3":
                return None  # invalid response, not an empty list
            raise AssertionError(path)

        async def preflight(*args, **kwargs):
            marks.append(kwargs["expected_exit_sol"])
            self.assertEqual(kwargs["remaining"], Decimal("300"))
            return Decimal("300"), Decimal("1"), "raydium"

        async def submit_order(**kwargs):
            calls.append(kwargs)
            return {"status": "confirmed", "fillApplied": True}

        async def simulator(**kwargs):
            raise AssertionError("preflight mocked")

        with patch("sniper_live_engine._prepare_safe_live_sell_chunk", new=preflight):
            result = await _submit_live_sell_in_chunks(
                request, telegram_id=7, position_id="p", mint=MINT,
                initial_quantity=Decimal("1000"), target_quantity=Decimal("300"),
                expected_exit_sol=Decimal("0.00001"), submit_order=submit_order,
                simulator=simulator,
            )
        self.assertEqual(marks, [Decimal("0.000003")])
        self.assertEqual(len(calls), 1)
        self.assertFalse(result["closed"])
        self.assertEqual(result["status"], "unknown")

    async def test_exit_worker_skips_stale_marks(self):
        async def request(method, path, payload=None):
            return [{
                "position_id": "11111111-1111-4111-8111-111111111111",
                "telegram_id": 7, "mint": MINT, "quantity": "1000",
                "net_pnl_pct": "34", "take_profit_pct": "12", "stop_loss_pct": "20",
                    "peak_net_pnl_pct": "42", "trailing_distance_pct": "8",
                "idle_exit_seconds": 3600, "last_mark_at": (NOW - timedelta(seconds=120)).isoformat(),
            }]
        async def submit_order(**kwargs):
            raise AssertionError("stale marks must not trigger an exit")
        result = await process_live_exit_positions(request, submit_order=submit_order, now=NOW)
        self.assertEqual(result["stale"], 1)
        self.assertEqual(result["triggered"], 0)

    async def test_stale_mark_does_not_block_elapsed_stagnation_exit(self):
        calls = []
        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            if path == "rpc/sniper_live_open_positions_v3":
                return [{
                    "position_id": "11111111-1111-4111-8111-111111111111",
                    "telegram_id": 7, "mint": MINT, "quantity": "1000",
                    "net_pnl_pct": "1", "take_profit_pct": "40", "stop_loss_pct": "20",
                    "idle_exit_seconds": 300,
                    "last_mark_at": (NOW - timedelta(seconds=180)).isoformat(),
                    "last_movement_at": (NOW - timedelta(seconds=301)).isoformat(),
                }]
            raise AssertionError(path)

        async def submit_order(**kwargs):
            calls.append(kwargs)
            return {"status": "confirmed"}

        result = await process_live_exit_positions(request, submit_order=submit_order, now=NOW)
        self.assertEqual(result["stale"], 1)
        self.assertEqual(result["triggered"], 1)
        self.assertEqual(calls[0]["side"], "sell")
        self.assertEqual(calls[0]["amount"], 1000.0)

    async def test_exit_worker_triggers_stagnation_exit(self):
        calls = []
        async def request(method, path, payload=None):
            if path in {"rpc/sniper_live_auto_park_repeated_6024", "rpc/sniper_live_sell_blocked_mints"}:
                return []
            return [{
                "position_id": "11111111-1111-4111-8111-111111111111",
                "telegram_id": 7, "mint": MINT, "quantity": "1000",
                "net_pnl_pct": "1", "take_profit_pct": "40", "stop_loss_pct": "20",
                "idle_exit_seconds": 600, "last_mark_at": NOW.isoformat(),
                "last_movement_at": (NOW - timedelta(seconds=601)).isoformat(),
            }]
        async def submit_order(**kwargs):
            calls.append(kwargs)
            return {"status": "confirmed"}
        result = await process_live_exit_positions(request, submit_order=submit_order, now=NOW)
        self.assertEqual(result["triggered"], 1)
        self.assertEqual(calls[0]["side"], "sell")


    async def test_blocked_sell_mint_is_skipped_without_parking_positions(self):
        calls = []
        position_id = "11111111-1111-4111-8111-111111111111"

        async def request(method, path, payload=None):
            calls.append(path)
            if path == "rpc/sniper_live_sell_blocked_mints":
                return [{"telegram_id": 7, "mint": MINT}]
            if path == "rpc/sniper_live_open_positions_v3":
                return [{
                    "position_id": position_id, "telegram_id": 7, "mint": MINT,
                    "quantity": "1000", "net_pnl_pct": "-30",
                    "take_profit_pct": "12", "stop_loss_pct": "20",
                    "peak_net_pnl_pct": "0", "trailing_distance_pct": "8",
                    "idle_exit_seconds": 3600, "last_mark_at": NOW.isoformat(),
                    "last_exit_order_id": None,
                }]
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            raise AssertionError(path)

        async def submit_order(**kwargs):
            self.fail("A mint with a pending/unreconciled SELL must not be submitted again")

        result = await process_live_exit_positions(
            request, submit_order=submit_order, now=NOW,
        )
        self.assertEqual(result["checked"], 1)
        self.assertEqual(result["triggered"], 0)
        self.assertEqual(result["errors"], 0)
        self.assertNotIn("rpc/sniper_live_auto_park_repeated_6024", calls)
        self.assertNotIn("rpc/sniper_live_auto_park_stale_pending_sells", calls)
        self.assertIn("rpc/sniper_live_sell_blocked_mints", calls)





class FirstLaunchAndBoostRetryMigrationTests(unittest.TestCase):
    def test_migration_relaxes_only_first_launch_share_and_window_and_guards_boost_retry(self):
        migration = (
            Path(__file__).resolve().parents[2]
            / "supabase" / "migrations"
            / "20261228202233_first_launch_40pct_four_second_and_boost_safe_retry.sql"
        ).read_text()
        self.assertIn("interval ''3 seconds''", migration)
        self.assertIn("interval ''4 seconds''", migration)
        self.assertIn("max_buy_share <= 0.50", migration)
        self.assertIn("max_buy_share <= 0.40", migration)
        self.assertIn("live_entry_flow_quality_v2", migration)
        self.assertIn("broadcast_started_at IS NOT NULL", migration)
        self.assertIn("boost_prior_order_execution_ambiguous", migration)
        self.assertIn("TO service_role", migration)

if __name__ == "__main__":
    unittest.main()


class LiveExitPositionRetentionTests(unittest.TestCase):
    def test_only_verified_below_fee_floor_exit_uses_guarded_park(self):
        engine = (
            Path(__file__).resolve().parents[1] / "sniper_live_engine.py"
        ).read_text(encoding="utf-8")
        self.assertIn("rpc/sniper_live_position_park_after_verified_exit_failure", engine)
        self.assertIn('if detail in {"live_sell_below_fee_floor", "live_sell_no_safe_chunk"}:', engine)
        self.assertIn("Provider/RPC/network failures do not start the timer and never", engine)



class LiveExitReasonPropagationTests(unittest.IsolatedAsyncioTestCase):
    async def test_adapter_sell_receives_persistent_exit_reason(self):
        calls = []

        async def submit_order(**kwargs):
            calls.append(kwargs)
            return {"status": "confirmed", "fillApplied": True}

        async def request(*args, **kwargs):
            return None

        result = await _submit_live_sell_in_chunks(
            request,
            telegram_id=7,
            position_id="position-1",
            mint=MINT,
            initial_quantity=Decimal("100"),
            submit_order=submit_order,
            exit_reason="flash_dump",
        )

        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["exit_reason"], "flash_dump")


class ConfirmedSellWalletReconciliationTests(unittest.IsolatedAsyncioTestCase):
    async def test_confirmed_sell_balance_uses_signature_and_exact_wallet_amount(self):
        from sniper_live_engine import _verified_confirmed_sell_wallet_balance
        signature = "1" * 88
        async def request(method, path, payload=None):
            self.assertEqual(path, "rpc/sniper_live_order_wallet_get")
            return {
                "publicKey": "11111111111111111111111111111111",
                "orderStatus": "confirmed",
                "hasFill": True,
                "signature": signature,
            }
        with (
            patch("sniper_live_engine._signed_sell_chain_status_allows_retry",
                  new=AsyncMock(return_value=True)) as chain,
            patch("sniper_live_engine.get_wallet_token_balance",
                  new=AsyncMock(return_value={"amount": "12.000001", "decimals": 6})) as balance,
        ):
            amount = await _verified_confirmed_sell_wallet_balance(request, "order-1", MINT)
        self.assertEqual(amount, Decimal("12.000001"))
        chain.assert_awaited_once_with(signature, "confirmed")
        balance.assert_awaited_once_with("11111111111111111111111111111111", MINT)

    async def test_confirmed_sell_wallet_balance_fails_closed_without_chain_confirmation(self):
        from sniper_live_engine import _verified_confirmed_sell_wallet_balance
        async def request(method, path, payload=None):
            return {
                "publicKey": "11111111111111111111111111111111",
                "orderStatus": "confirmed",
                "hasFill": True,
                "signature": "1" * 88,
            }
        balance = AsyncMock(return_value={"amount": "0", "decimals": 6})
        with (
            patch("sniper_live_engine._signed_sell_chain_status_allows_retry",
                  new=AsyncMock(return_value=False)),
            patch("sniper_live_engine.get_wallet_token_balance", new=balance),
        ):
            amount = await _verified_confirmed_sell_wallet_balance(request, "order-1", MINT)
        self.assertIsNone(amount)
        balance.assert_not_awaited()



class ExpiredUnknownSellChainVerificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_unknown_sell_retry_blocks_confirmed_signature(self):
        from sniper_live_engine import _verified_expired_unknown_sell_retry
        order_id = "22222222-2222-4222-8222-222222222222"
        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_unknown_orders":
                return [{
                    "order_id": order_id, "side": "sell",
                    "created_at": (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(),
                }]
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "publicKey": "11111111111111111111111111111111",
                    "orderStatus": "unknown", "signature": "1" * 88,
                }
            raise AssertionError(path)
        balance = AsyncMock(return_value={"amount": "10", "decimals": 6})
        with (
            patch("sniper_live_engine.fetch_signature_status", new=AsyncMock(return_value={
                "confirmationStatus": "confirmed", "err": None,
            })),
            patch("sniper_live_engine.get_wallet_token_balance", new=balance),
        ):
            allowed = await _verified_expired_unknown_sell_retry(request, order_id, MINT)
        self.assertFalse(allowed)
        balance.assert_not_awaited()

    async def test_expired_unknown_sell_retry_requires_signature_metadata(self):
        from sniper_live_engine import _verified_expired_unknown_sell_retry
        order_id = "33333333-3333-4333-8333-333333333333"
        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_unknown_orders":
                return [{
                    "order_id": order_id, "side": "sell",
                    "created_at": (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(),
                }]
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "publicKey": "11111111111111111111111111111111",
                    "orderStatus": "unknown",
                }
            raise AssertionError(path)
        balance = AsyncMock(return_value={"amount": "10", "decimals": 6})
        with patch("sniper_live_engine.get_wallet_token_balance", new=balance):
            allowed = await _verified_expired_unknown_sell_retry(request, order_id, MINT)
        self.assertFalse(allowed)
        balance.assert_not_awaited()

    async def test_stale_unknown_sell_cleanup_requires_chain_failure_proof(self):
        from sniper_live_engine import _expire_verified_stale_unknown_sells_for_mint
        order_id = "44444444-4444-4444-8444-444444444444"
        calls = []
        async def request(method, path, payload=None):
            calls.append(path)
            if path == "rpc/sniper_live_exit_retry_allowed":
                return True
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "publicKey": "11111111111111111111111111111111",
                    "orderStatus": "unknown", "signature": "1" * 88,
                }
            if path == "rpc/sniper_live_order_transition":
                return {"status": "failed"}
            raise AssertionError(path)
        unknown = [{
            "order_id": order_id, "side": "sell", "mint": MINT, "telegram_id": 7,
            "created_at": (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(),
        }]
        with (
            patch("sniper_live_engine.fetch_signature_status", new=AsyncMock(return_value={
                "confirmationStatus": "confirmed", "err": None,
            })),
            patch("sniper_live_engine.get_wallet_token_balance",
                  new=AsyncMock(return_value={"amount": "10", "decimals": 6})),
        ):
            expired = await _expire_verified_stale_unknown_sells_for_mint(
                request, telegram_id=7, mint=MINT,
                expected_quantity=Decimal("10"), unknown_sell_orders=unknown,
            )
        self.assertEqual(expired, [])
        self.assertNotIn("rpc/sniper_live_order_transition", calls)


    async def test_auto_exit_does_not_bypass_signed_failed_sell_chain_verification(self):
        position_id = "11111111-1111-4111-8111-111111111111"
        old_order_id = "22222222-2222-4222-8222-222222222222"
        signature = "1" * 88
        submitted = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            if path == "rpc/sniper_live_open_positions_v3":
                return [{
                    "position_id": position_id, "telegram_id": 7, "mint": MINT,
                    "quantity": "1000", "net_pnl_pct": "-30",
                    "take_profit_pct": "12", "stop_loss_pct": "20",
                    "peak_net_pnl_pct": "0", "trailing_distance_pct": "8",
                    "idle_exit_seconds": 3600, "last_mark_at": NOW.isoformat(),
                    "last_exit_order_id": old_order_id,
                }]
            if path == "rpc/sniper_live_exit_retry_allowed":
                return True
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "publicKey": "11111111111111111111111111111111",
                    "orderStatus": "failed", "signature": signature,
                }
            raise AssertionError(path)

        async def submit_order(**kwargs):
            submitted.append(kwargs)
            return {"status": "confirmed", "fillApplied": True, "orderId": "new-order"}

        balance = AsyncMock(return_value={"amount": "1000", "rawAmount": "1000000000", "decimals": 6})
        with (
            patch("sniper_live_engine.fetch_signature_status", new=AsyncMock(return_value={
                "confirmationStatus": "confirmed", "err": None,
            })),
            patch("sniper_live_engine.get_wallet_token_balance", new=balance),
        ):
            result = await process_live_exit_positions(
                request, submit_order=submit_order, now=NOW,
            )

        self.assertEqual(result["triggered"], 0)
        self.assertEqual(submitted, [])
        balance.assert_not_awaited()


class ConfirmedPartialSellRetryGateFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_confirmed_partial_fill_can_continue_when_generic_gate_is_false(self):
        position_id = "11111111-1111-4111-8111-111111111111"
        old_order_id = "22222222-2222-4222-8222-222222222222"
        signature = "1" * 88
        submitted = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_sell_blocked_mints":
                return []
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            if path == "rpc/sniper_live_open_positions_v3":
                return [{
                    "position_id": position_id, "telegram_id": 7, "mint": MINT,
                    "quantity": "1000", "net_pnl_pct": "-30",
                    "take_profit_pct": "12", "stop_loss_pct": "20",
                    "peak_net_pnl_pct": "0", "trailing_distance_pct": "8",
                    "idle_exit_seconds": 3600, "last_mark_at": NOW.isoformat(),
                    "last_exit_order_id": old_order_id,
                }]
            if path == "rpc/sniper_live_exit_retry_allowed":
                return False
            if path == "rpc/sniper_live_unknown_orders":
                return []
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "publicKey": "11111111111111111111111111111111",
                    "orderStatus": "confirmed", "hasFill": True, "signature": signature,
                }
            raise AssertionError(path)

        async def submit_order(**kwargs):
            submitted.append(kwargs)
            return {"status": "confirmed", "fillApplied": True, "orderId": "new-order"}

        balance = AsyncMock(return_value={
            "amount": "750", "rawAmount": "750000000", "decimals": 6,
        })
        with (
            patch("sniper_live_engine.fetch_signature_status", new=AsyncMock(return_value={
                "confirmationStatus": "confirmed", "err": None,
            })) as chain,
            patch("sniper_live_engine.get_wallet_token_balance", new=balance),
        ):
            result = await process_live_exit_positions(
                request, submit_order=submit_order, now=NOW,
            )

        self.assertEqual(result["triggered"], 1)
        self.assertEqual(len(submitted), 1)
        self.assertEqual(submitted[0]["mint"], MINT)
        chain.assert_awaited_once_with(signature)
        balance.assert_awaited_once_with("11111111111111111111111111111111", MINT)


# A confirmed partial fill may continue only after fresh chain and wallet-balance proof.
class ConfirmedPartialSellRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_auto_exit_allows_next_chunk_after_chain_verified_partial_sell(self):
        position_id = "11111111-1111-4111-8111-111111111111"
        old_order_id = "22222222-2222-4222-8222-222222222222"
        signature = "1" * 88
        submitted = []

        async def request(method, path, payload=None):
            if path == "rpc/sniper_live_flash_dump_mints":
                return []
            if path == "rpc/sniper_live_open_positions_v3":
                return [{
                    "position_id": position_id, "telegram_id": 7, "mint": MINT,
                    "quantity": "1000", "net_pnl_pct": "-30",
                    "take_profit_pct": "12", "stop_loss_pct": "20",
                    "peak_net_pnl_pct": "0", "trailing_distance_pct": "8",
                    "idle_exit_seconds": 3600, "last_mark_at": NOW.isoformat(),
                    "last_exit_order_id": old_order_id,
                }]
            if path == "rpc/sniper_live_exit_retry_allowed":
                return True
            if path == "rpc/sniper_live_unknown_orders":
                return []
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "publicKey": "11111111111111111111111111111111",
                    "orderStatus": "confirmed", "hasFill": True, "signature": signature,
                }
            raise AssertionError(path)

        async def submit_order(**kwargs):
            submitted.append(kwargs)
            return {"status": "confirmed", "fillApplied": True, "orderId": "new-order"}

        balance = AsyncMock(return_value={"amount": "750", "rawAmount": "750000000", "decimals": 6})
        with (
            patch("sniper_live_engine.fetch_signature_status", new=AsyncMock(return_value={
                "confirmationStatus": "confirmed", "err": None,
            })) as chain,
            patch("sniper_live_engine.get_wallet_token_balance", new=balance),
        ):
            result = await process_live_exit_positions(
                request, submit_order=submit_order, now=NOW,
            )

        self.assertEqual(result["triggered"], 1)
        self.assertEqual(len(submitted), 1)
        self.assertEqual(submitted[0]["mint"], MINT)
        chain.assert_awaited_once_with(signature)
        balance.assert_awaited_once_with("11111111111111111111111111111111", MINT)


class ConfirmedSellZeroBalanceReconciliationTests(unittest.IsolatedAsyncioTestCase):
    async def test_closes_only_after_confirmed_fill_signature_and_exact_zero_balance(self):
        order_id = "22222222-2222-4222-8222-222222222222"
        position_id = "11111111-1111-4111-8111-111111111111"
        signature = "1" * 88
        calls = []

        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "publicKey": "11111111111111111111111111111111",
                    "orderStatus": "confirmed", "hasFill": True,
                    "signature": signature,
                }
            if path == "rpc/sniper_live_position_close_confirmed_zero_balance":
                return {"closed": True, "closeReason": "confirmed_sell_zero_balance_reconciled"}
            raise AssertionError(path)

        balance = AsyncMock(return_value={
            "amount": "0", "rawAmount": "0", "decimals": 6,
        })
        with (
            patch("sniper_live_engine.fetch_signature_status", new=AsyncMock(return_value={
                "confirmationStatus": "confirmed", "err": None,
            })),
            patch("sniper_live_engine.get_wallet_token_balance", new=balance),
        ):
            from sniper_live_engine import _reconcile_confirmed_sell_zero_balance
            closed = await _reconcile_confirmed_sell_zero_balance(
                request, position_id=position_id, order_id=order_id, mint=MINT,
                expected_quantity=Decimal("123.45"),
            )

        self.assertTrue(closed)
        balance.assert_awaited_once_with("11111111111111111111111111111111", MINT)
        close_payload = next(payload for path, payload in calls
                             if path == "rpc/sniper_live_position_close_confirmed_zero_balance")
        self.assertEqual(close_payload["p_observed_raw_amount"], "0")
        self.assertEqual(close_payload["p_signature"], signature)

    async def test_positive_wallet_balance_never_closes_position(self):
        calls = []

        async def request(method, path, payload=None):
            calls.append(path)
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "publicKey": "11111111111111111111111111111111",
                    "orderStatus": "confirmed", "hasFill": True,
                    "signature": "1" * 88,
                }
            raise AssertionError(path)

        with (
            patch("sniper_live_engine.fetch_signature_status", new=AsyncMock(return_value={
                "confirmationStatus": "confirmed", "err": None,
            })),
            patch("sniper_live_engine.get_wallet_token_balance", new=AsyncMock(return_value={
                "amount": "1.25", "rawAmount": "1250000", "decimals": 6,
            })),
        ):
            from sniper_live_engine import _reconcile_confirmed_sell_zero_balance
            closed = await _reconcile_confirmed_sell_zero_balance(
                request, position_id="11111111-1111-4111-8111-111111111111",
                order_id="22222222-2222-4222-8222-222222222222", mint=MINT,
                expected_quantity=Decimal("123.45"),
            )

        self.assertFalse(closed)
        self.assertNotIn("rpc/sniper_live_position_close_confirmed_zero_balance", calls)
