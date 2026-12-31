"""Positive canonical ATA fallback does not establish total wallet balance."""
import unittest
import base64
from unittest.mock import AsyncMock, patch
from decimal import Decimal
from solders.pubkey import Pubkey
import sniper_execution as execution
import sniper_live_engine as engine


class PositiveCanonicalSellBalanceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owner = str(Pubkey.new_unique())
        self.mint = str(Pubkey.new_unique())

    def response(self, program, raw="1234567"):
        programs = (execution.SPL_TOKEN_PROGRAM_ID, execution.TOKEN_2022_PROGRAM_ID)
        mint = {"owner": program, "executable": False, "data": {"parsed": {
            "type": "mint", "info": {"decimals": 6}}}}
        ata = {"owner": program, "executable": False, "data": {"parsed": {
            "type": "account", "info": {"owner": self.owner, "mint": self.mint,
                "state": "initialized", "tokenAmount": {"amount": raw, "decimals": 6}}}}}
        values = [mint, None, None]
        values[1 + programs.index(program)] = ata
        return {"value": values}

    async def test_positive_ata_for_both_token_programs(self):
        for program in (execution.SPL_TOKEN_PROGRAM_ID, execution.TOKEN_2022_PROGRAM_ID):
            with patch.object(execution, "_solana_rpc_call", new=AsyncMock(
                    return_value=self.response(program))) as rpc:
                result = await execution.get_positive_canonical_sell_balance(self.owner, self.mint)
            self.assertEqual(Decimal(result["amount"]), Decimal("1.234567"))
            self.assertEqual(result["balanceScope"], "canonical_positive_lower_bound")
            method, params = rpc.call_args.args
            self.assertEqual(method, "getMultipleAccounts")
            self.assertEqual(params[0][0], self.mint)
            self.assertEqual(params[1]["commitment"], "confirmed")
            ata = Pubkey.find_program_address([
                bytes(Pubkey.from_string(self.owner)), bytes(Pubkey.from_string(program)),
                bytes(Pubkey.from_string(self.mint)),
            ], Pubkey.from_string("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"))[0]
            self.assertIn(str(ata), params[0][1:])

    async def test_no_ata_or_zero_never_implies_zero_wallet(self):
        program = execution.SPL_TOKEN_PROGRAM_ID
        missing = self.response(program)
        missing["value"][1] = None
        for response in (missing, self.response(program, "0"), {"value": []}):
            with patch.object(execution, "_solana_rpc_call", new=AsyncMock(return_value=response)):
                with self.assertRaisesRegex(execution.LiveExecutionError, "canonical_sell_balance_unverified"):
                    await execution.get_positive_canonical_sell_balance(self.owner, self.mint)

    async def test_exact_program_accounts_fallback_sums_all_owner_mint_accounts(self):
        for program in (execution.SPL_TOKEN_PROGRAM_ID, execution.TOKEN_2022_PROGRAM_ID):
            mint_account = {"owner": program, "executable": False, "data": {"parsed": {
                "type": "mint", "info": {"decimals": 6}}}}
            def account(raw_amount):
                data = bytearray(109)
                data[0:32] = bytes(Pubkey.from_string(self.mint))
                data[32:64] = bytes(Pubkey.from_string(self.owner))
                data[64:72] = int(raw_amount).to_bytes(8, "little")
                data[108] = 1
                return {"account": {"owner": program, "data": [
                    base64.b64encode(data).decode("ascii"), "base64"]}}
            async def rpc(method, params):
                if method == "getTokenAccountsByOwner":
                    raise execution.LiveExecutionError("solana_rpc_request_inconclusive")
                if method == "getAccountInfo":
                    return {"value": mint_account}
                if method == "getProgramAccounts":
                    self.assertEqual(params[0], program)
                    self.assertEqual(params[1]["filters"], [
                        {"memcmp": {"offset": 0, "bytes": self.mint}},
                        {"memcmp": {"offset": 32, "bytes": self.owner}},
                    ])
                    self.assertEqual(params[1]["dataSlice"], {"offset": 0, "length": 109})
                    return [account(1_234_567), account(765_433)]
                raise AssertionError(method)
            with patch.object(execution, "_solana_rpc_call", side_effect=rpc):
                result = await execution.get_wallet_token_balance(self.owner, self.mint)
            self.assertEqual(result["rawAmount"], "2000000")
            self.assertEqual(Decimal(result["amount"]), Decimal("2"))
            self.assertEqual(result["decimals"], 6)
            self.assertEqual(result["balanceScope"], "program_accounts_exact")

    async def test_exact_program_accounts_fallback_can_prove_zero_only_after_successful_query(self):
        program = execution.SPL_TOKEN_PROGRAM_ID
        mint_account = {"owner": program, "executable": False, "data": {"parsed": {
            "type": "mint", "info": {"decimals": 9}}}}
        async def rpc(method, params):
            if method == "getTokenAccountsByOwner":
                raise execution.LiveExecutionError("solana_rpc_request_inconclusive")
            if method == "getAccountInfo":
                return {"value": mint_account}
            if method == "getProgramAccounts":
                return []
            raise AssertionError(method)
        with patch.object(execution, "_solana_rpc_call", side_effect=rpc):
            result = await execution.get_wallet_token_balance(self.owner, self.mint)
        self.assertEqual(result["rawAmount"], "0")
        self.assertEqual(result["amount"], "0E-9")
        self.assertEqual(result["balanceScope"], "program_accounts_exact")

    async def test_exact_program_accounts_fallback_rejects_mismatched_account_identity(self):
        program = execution.SPL_TOKEN_PROGRAM_ID
        mint_account = {"owner": program, "executable": False, "data": {"parsed": {
            "type": "mint", "info": {"decimals": 6}}}}
        data = bytearray(109)
        data[0:32] = bytes(Pubkey.new_unique())
        data[32:64] = bytes(Pubkey.from_string(self.owner))
        data[64:72] = (100).to_bytes(8, "little")
        data[108] = 1
        async def rpc(method, params):
            if method == "getTokenAccountsByOwner":
                raise execution.LiveExecutionError("solana_rpc_request_inconclusive")
            if method == "getAccountInfo":
                return {"value": mint_account}
            if method == "getProgramAccounts":
                return [{"account": {"owner": program, "data": [
                    base64.b64encode(data).decode("ascii"), "base64"]}}]
            raise AssertionError(method)
        with patch.object(execution, "_solana_rpc_call", side_effect=rpc):
            with self.assertRaisesRegex(execution.LiveExecutionError, "identity_mismatch"):
                await execution.get_wallet_token_balance(self.owner, self.mint)

    async def test_exact_program_accounts_fallback_does_not_mask_non_inconclusive_errors(self):
        for code in ("solana_token_balance_parse_failed", "solana_token_balance_response_invalid"):
            fallback = AsyncMock()
            with patch.object(execution, "_solana_rpc_call", new=AsyncMock(
                    side_effect=execution.LiveExecutionError(code))):
                with self.assertRaisesRegex(execution.LiveExecutionError, code):
                    await execution.get_wallet_token_balance(self.owner, self.mint)
            fallback.assert_not_awaited()

    async def test_frozen_and_wrong_owner_mint_program_rejected(self):
        program = execution.SPL_TOKEN_PROGRAM_ID
        for field, value in (("owner", self.mint), ("mint", self.owner), ("state", "frozen")):
            response = self.response(program)
            response["value"][1]["data"]["parsed"]["info"][field] = value
            with patch.object(execution, "_solana_rpc_call", new=AsyncMock(return_value=response)):
                with self.assertRaises(execution.LiveExecutionError):
                    await execution.get_positive_canonical_sell_balance(self.owner, self.mint)
        response = self.response(program)
        response["value"][1]["owner"] = execution.TOKEN_2022_PROGRAM_ID
        with patch.object(execution, "_solana_rpc_call", new=AsyncMock(return_value=response)):
            with self.assertRaises(execution.LiveExecutionError):
                await execution.get_positive_canonical_sell_balance(self.owner, self.mint)

    async def test_only_inconclusive_rpc_uses_fallback(self):
        positive = {"amount": "2", "rawAmount": "200", "decimals": 2}
        fallback = AsyncMock(return_value=positive)
        with patch.object(engine, "get_positive_canonical_sell_balance", fallback), patch.object(
            engine, "get_wallet_token_balance", new=AsyncMock(
                side_effect=execution.LiveExecutionError("solana_rpc_request_inconclusive"))
        ):
            self.assertEqual(await engine._positive_live_sell_balance(self.owner, self.mint), positive)
        fallback.assert_awaited_once_with(self.owner, self.mint)
        fallback.reset_mock()
        with patch.object(engine, "get_positive_canonical_sell_balance", fallback), patch.object(
            engine, "get_wallet_token_balance", new=AsyncMock(return_value={"amount": "0"})
        ):
            self.assertEqual(await engine._positive_live_sell_balance(self.owner, self.mint), {"amount": "0"})
        fallback.assert_not_awaited()
        with patch.object(engine, "get_positive_canonical_sell_balance", fallback), patch.object(
            engine, "get_wallet_token_balance", new=AsyncMock(
                side_effect=execution.LiveExecutionError("solana_token_balance_parse_failed"))
        ):
            with self.assertRaisesRegex(execution.LiveExecutionError, "parse_failed"):
                await engine._positive_live_sell_balance(self.owner, self.mint)
        fallback.assert_not_awaited()

    async def test_confirmed_fill_recovery_fallback_opt_in_only(self):
        wallet = {"publicKey": self.owner, "orderStatus": "confirmed", "hasFill": True, "signature": "sig"}
        request = AsyncMock(return_value=wallet)
        fallback = AsyncMock(return_value={"amount": "2"})
        with patch.object(engine, "_signed_sell_chain_status_allows_retry", new=AsyncMock(return_value=True)), patch.object(
            engine, "get_wallet_token_balance", new=AsyncMock(
                side_effect=execution.LiveExecutionError("solana_rpc_request_inconclusive"))
        ), patch.object(engine, "get_positive_canonical_sell_balance", fallback):
            self.assertIsNone(await engine._verified_confirmed_sell_wallet_balance(request, "order", self.mint))
            fallback.assert_not_awaited()
            self.assertEqual(await engine._verified_confirmed_sell_wallet_balance(
                request, "order", self.mint, allow_positive_ata_fallback=True), Decimal("2"))
        fallback.assert_awaited_once_with(self.owner, self.mint)

    async def test_hot_sell_uses_confirmed_positive_ata_without_owner_enumeration(self):
        positive = {"amount": "2", "rawAmount": "200", "decimals": 2,
                    "balanceScope": "canonical_positive_lower_bound"}
        with patch.object(engine, "get_positive_canonical_sell_balance", new=AsyncMock(
                return_value=positive)) as canonical, patch.object(
                engine, "get_wallet_token_balance", new=AsyncMock()) as exact:
            result = await engine._positive_live_sell_balance(self.owner, self.mint, prefer_canonical=True)
        self.assertEqual(result, positive)
        canonical.assert_awaited_once_with(self.owner, self.mint)
        exact.assert_not_awaited()

    async def test_missing_hot_ata_requires_exact_balance_proof(self):
        for exact_balance in ({"amount": "0"}, {"amount": "12", "decimals": 2}):
            with patch.object(engine, "get_positive_canonical_sell_balance", new=AsyncMock(
                    side_effect=execution.LiveExecutionError("canonical_sell_balance_unverified"))), patch.object(
                    engine, "get_wallet_token_balance", new=AsyncMock(return_value=exact_balance)) as exact:
                result = await engine._positive_live_sell_balance(self.owner, self.mint, prefer_canonical=True)
            self.assertEqual(result, exact_balance)
            exact.assert_awaited_once_with(self.owner, self.mint)
        with patch.object(engine, "get_positive_canonical_sell_balance", new=AsyncMock(
                side_effect=execution.LiveExecutionError("canonical_sell_balance_unverified"))), patch.object(
                engine, "get_wallet_token_balance", new=AsyncMock(
                    side_effect=execution.LiveExecutionError("solana_rpc_request_inconclusive"))):
            with self.assertRaisesRegex(execution.LiveExecutionError, "solana_rpc_request_inconclusive"):
                await engine._positive_live_sell_balance(self.owner, self.mint, prefer_canonical=True)

    def test_tls_failure_quarantines_endpoint_not_only_method(self):
        class FakeTLSFailure(Exception):
            pass
        with patch.object(execution, "ClientConnectorSSLError", FakeTLSFailure), patch.object(
                execution, "_cooldown_provider") as cooldown:
            execution._cooldown_rpc_transport_exception("quicknode", FakeTLSFailure(), scope="method:getAccountInfo")
            cooldown.assert_called_once_with("quicknode")
            cooldown.reset_mock()
            execution._cooldown_rpc_transport_exception("publicnode", TimeoutError(), scope="method:getAccountInfo")
            cooldown.assert_called_once_with("publicnode", scope="method:getAccountInfo")
