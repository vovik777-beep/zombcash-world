"""Mayhem low-reserve parking frees slots without treating provider errors as burn proof."""
import unittest
from pathlib import Path
from decimal import Decimal
from unittest.mock import AsyncMock, patch
import sniper_live_engine as engine


class MayhemParkingTests(unittest.IsolatedAsyncioTestCase):
    def curve(self, **overrides):
        return {"is_mayhem_mode": True, "complete": False,
                "quote_mint": "11111111111111111111111111111111",
                "real_quote_reserves": 0, **overrides}

    async def test_fresh_onchain_mayhem_reserve_proof(self):
        with patch.object(engine, "_get_pump_curve_state", new=AsyncMock(
                return_value=self.curve(real_quote_reserves=29))) as read, patch.object(
                engine, "_sell_min_fee_lamports", return_value=Decimal(6000)):
            self.assertTrue(await engine._mayhem_curve_reserve_below_fee("mint"))
            read.assert_awaited_once_with("mint", force_refresh=True)

    async def test_nonmayhem_migrated_nonsol_or_unknown_reserve_never_qualifies(self):
        cases = [None, {}, self.curve(is_mayhem_mode=False),
                 self.curve(is_mayhem_mode=None), self.curve(complete=True),
                 self.curve(complete=None), self.curve(quote_mint="USDC"),
                 self.curve(real_quote_reserves=None), self.curve(real_quote_reserves=-1),
                 self.curve(real_quote_reserves=True), self.curve(real_quote_reserves="0"),
                 self.curve(real_quote_reserves=6000), self.curve(real_quote_reserves=6001)]
        for curve in cases:
            with self.subTest(curve=curve), patch.object(
                    engine, "_get_pump_curve_state", new=AsyncMock(return_value=curve)), patch.object(
                    engine, "_sell_min_fee_lamports", return_value=Decimal(6000)):
                self.assertFalse(await engine._mayhem_curve_reserve_below_fee("mint"))
        with patch.object(engine, "_get_pump_curve_state", new=AsyncMock(side_effect=TimeoutError)):
            self.assertFalse(await engine._mayhem_curve_reserve_below_fee("mint"))

    async def check(self, *, allow=True, fresh_curve=True, balances=None,
                    route_error="live_sell_route_check_inconclusive:jupiter:http_400"):
        async def request(method, path, **kwargs):
            if path.endswith("sniper_user_settings_get"):
                return {}
            if path.endswith("sniper_wallet_get"):
                return {"publicKey": "wallet", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)
        balance = {"amount": "10", "rawAmount": "1000", "decimals": 2}
        balances = balances if balances is not None else [balance, balance]
        probe = AsyncMock(side_effect=RuntimeError(route_error)) if route_error else AsyncMock(return_value=(Decimal(10), Decimal(".01"), "jupiter"))
        with patch.object(engine, "get_wallet_token_balance", new=AsyncMock(side_effect=balances)), patch.object(
            engine, "_prepare_safe_live_sell_chunk", probe
        ), patch.object(engine, "_mayhem_curve_reserve_below_fee", new=AsyncMock(return_value=fresh_curve)) as chain:
            result = await engine._verified_live_park_preflight(
                request, telegram_id=1, mint="mint", quantity=Decimal(10), allow_mayhem_curve_park=allow)
        return result, probe, chain

    async def test_mayhem_exception_requires_fresh_recheck_and_full_wallet_balance(self):
        result, probe, chain = await self.check()
        self.assertEqual(result, (True, engine._MAYHEM_CURVE_PARK_VERIFICATION, Decimal("10")))
        self.assertTrue(probe.call_args.kwargs["require_conclusive_routes"])
        self.assertTrue(probe.call_args.kwargs["parking_probe"])
        chain.assert_awaited_once_with("mint")

    async def test_generic_park_path_unchanged(self):
        result, _, chain = await self.check(allow=False)
        self.assertFalse(result[0])
        chain.assert_not_awaited()
        result, _, chain = await self.check(allow=False, route_error="live_sell_no_safe_chunk")
        self.assertEqual(result, (True, "all_sell_routes_checked_no_safe_chunk", Decimal("10")))
        chain.assert_not_awaited()

    async def test_viable_alternative_route_prevents_parking(self):
        result, _, chain = await self.check(route_error=None)
        self.assertEqual(result, (False, "safe_sell_route_available", Decimal("10")))
        chain.assert_not_awaited()

    async def test_mayhem_can_park_on_rpc_inconclusive_after_exact_balance_and_curve_proof(self):
        for error in (
            "solana_rpc_request_inconclusive",
            "canonical_sell_balance_unverified",
            "no_eligible_providers",
            "live_sell_route_check_inconclusive:jupiter:http_429",
        ):
            with self.subTest(error=error):
                result, probe, chain = await self.check(route_error=error)
                self.assertEqual(
                    result,
                    (True, engine._MAYHEM_CURVE_PARK_VERIFICATION, Decimal("10")),
                )
                probe.assert_awaited_once()
                chain.assert_awaited_once_with("mint")

    async def test_non_mayhem_rpc_inconclusive_never_parks(self):
        result, _, chain = await self.check(allow=False, route_error="solana_rpc_request_inconclusive")
        self.assertFalse(result[0])
        chain.assert_not_awaited()

    def test_exit_sweep_routes_rpc_inconclusive_into_mayhem_guard(self):
        source = (Path(engine.__file__).resolve()).read_text(encoding="utf-8")
        self.assertIn('"solana_rpc_request_inconclusive"', source)
        self.assertIn('"canonical_sell_balance_unverified"', source)
        self.assertIn('"no_eligible_providers"', source)

    async def test_replenished_curve_and_wallet_mismatch_hold_slot(self):
        result, _, _ = await self.check(fresh_curve=False)
        self.assertEqual(result, (False, "mayhem_curve_proof_missing_or_changed", None))
        result, probe, _ = await self.check(balances=[{"amount": "0", "decimals": 2}])
        self.assertFalse(result[0])
        probe.assert_not_awaited()
        result, _, chain = await self.check(balances=[{"amount": "10", "decimals": 2},
                                                       {"amount": "9", "decimals": 2}])
        self.assertEqual(result, (False, "wallet_balance_changed_after_route_probe", None))
        chain.assert_not_awaited()


class EconomicParkingTests(unittest.IsolatedAsyncioTestCase):
    async def check(self, *, jupiter=None, second=True, mark=Decimal("0.000002"),
                    balances=None, chunk=Decimal("100"), strict_only=False):
        async def request(method, path, **kwargs):
            if path.endswith("sniper_user_settings_get"):
                return {"max_slippage_bps": 300}
            if path.endswith("sniper_wallet_get"):
                return {"publicKey": "wallet", "status": "active", "custodyMode": "managed"}
            raise AssertionError(path)

        async def simulate(**kwargs):
            if kwargs["pool"] == "jupiter":
                if jupiter is False:
                    raise RuntimeError("jupiter_timeout")
                return jupiter if jupiter is not None else {
                    "ok": True, "outAmount": "1800", "minAmountOut": "1743"}
            if kwargs["pool"] == "shrine" and second:
                return {"ok": True}
            raise RuntimeError("pumpportal_http_400")

        balance = {"amount": "10", "rawAmount": "1000", "decimals": 2}
        read = AsyncMock(return_value=balance) if balances is None else AsyncMock(side_effect=balances)
        with patch.object(engine, "get_wallet_token_balance", read), patch.object(
            engine, "_sell_min_fee_lamports", return_value=Decimal("6000")
        ), patch.object(engine, "_configured_live_sell_chunk_limit", return_value=chunk), patch.object(
            engine, "_live_sell_provider_rate_limited", return_value=False
        ), patch.object(engine, "_record_live_sell_preflight_failure"):
            if strict_only:
                with self.assertRaisesRegex(RuntimeError, "live_sell_route_check_inconclusive"):
                    await engine._prepare_safe_live_sell_chunk(
                        request, telegram_id=1, mint="mint", remaining=Decimal("10"),
                        simulator=simulate, expected_exit_sol=mark,
                        require_conclusive_routes=True, bypass_preflight_cooldown=True, manual_probe=True)
                return
            return await engine._verified_live_park_preflight(
                request, telegram_id=1, mint="mint", quantity=Decimal("10"),
                simulator=simulate, expected_exit_sol=mark, allow_economic_park=True)

    async def test_full_position_dust_with_successful_alternate_simulation_can_park(self):
        self.assertEqual(await self.check(),
                         (True, engine._ECONOMIC_PARK_VERIFICATION, Decimal("10")))

    async def test_minimum_is_not_gross_quote(self):
        self.assertFalse((await self.check(jupiter={"ok": True, "minAmountOut": "1743"}))[0])

    async def test_gross_above_fee_blocks_even_if_slippage_minimum_is_low(self):
        self.assertFalse((await self.check(jupiter={"ok": True, "outAmount": "6500",
                                                   "minAmountOut": "1743"}))[0])

    async def test_viable_route_blocks_parking(self):
        result = await self.check(jupiter={"ok": True, "outAmount": "9000", "minAmountOut": "8000"})
        self.assertEqual(result[1], "safe_sell_route_available")

    async def test_rpc_failure_or_missing_second_simulation_is_not_proof(self):
        self.assertFalse((await self.check(jupiter=False))[0])
        self.assertFalse((await self.check(second=False))[0])

    async def test_missing_or_non_dust_mark_and_partial_probe_do_not_qualify(self):
        for mark in (None, Decimal("0"), Decimal("0.01"), Decimal("NaN")):
            with self.subTest(mark=mark):
                self.assertFalse((await self.check(mark=mark))[0])
        self.assertFalse((await self.check(chunk=Decimal("5")))[0])

    async def test_changed_balance_blocks_parking(self):
        balance = {"amount": "10", "decimals": 2}
        self.assertFalse((await self.check(balances=[
            balance, balance, {"amount": "9", "decimals": 2}]))[0])

    async def test_strict_burn_probe_still_rejects_inconclusive_routes(self):
        await self.check(strict_only=True)
