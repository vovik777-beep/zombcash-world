import os
import base58
import unittest
from decimal import Decimal
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from sniper_execution import (
    LiveExecutionDisabled,
    check_execution_rpc,
    build_pumpportal_trade_request,
    live_execution_enabled,
    live_execution_ready,
    classify_signature_status,
    _append_pump_v2_remaining_account,
    _prepare_local_trade_order_v2_accounts,
    _get_pump_curve_state,
    _get_preflighted_shrine_sell_order,
    _pump_sell_v3_min_output_lamports,
    WRAPPED_SOL_MINT,
    _broadcast_signed_transaction_via_rpc,
    _relay_identical_signed_transaction,
    _expand_message_v0_account_keys,
    simulate_pumpportal_sell,
    simulate_jupiter_sell,
    simulate_shrine_sell,
    execute_shrine_local_trade,
    _token_amount_to_base_units,
    _jupiter_order_query_params,
    _jupiter_safe_error_suffix,
    _sign_jupiter_transaction,
    _sign_versioned_transaction,
    _build_signed_pumpportal_transaction,
    execute_jupiter_local_trade,
    LiveExecutionError,
    _pump_buy_simulated_cost_components,
    _guard_jupiter_buy_cost,
    diagnose_jupiter_buy_cost,
    _guard_pump_buy_cost,
    _replace_unsigned_transaction_blockhash,
    _refresh_pump_buy_blockhash,
    _validate_dex_buy_economics,
    _validate_jupiter_pump_v3_quote_simulation,
    USDC_MINT,
)
from solders.hash import Hash
from solders.instruction import AccountMeta, CompiledInstruction, Instruction
from solders.transaction import VersionedTransaction
from solders.signature import Signature
from solders.keypair import Keypair
import base64
from solders.message import MessageAddressTableLookup, MessageHeader, MessageV0
from solders.pubkey import Pubkey


MINT = "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump"
WALLET = "11111111111111111111111111111111"



class DexBuyEconomicsTests(unittest.TestCase):
    def _quote(self):
        return {
            "inputMint": "So11111111111111111111111111111111111111112",
            "outputMint": MINT,
            "inAmount": "2000000",
            "outAmount": "1000000",
            "otherAmountThreshold": "970000",
            "swapMode": "ExactIn",
            "routePlan": [{"swapInfo": {"label": "fixture"}}],
            "slippageBps": "300",
            "priceImpact": "0.01",
            "signatureFeeLamports": "5000",
            "signatureFeePayer": WALLET,
            "prioritizationFeeLamports": "0",
            "prioritizationFeePayer": WALLET,
            "rentFeeLamports": "0",
            "rentFeePayer": WALLET,
        }

    def test_boost_listing_quote_does_not_require_strategy_reference_price(self):
        minimum = _validate_dex_buy_economics(
            self._quote(), mint=MINT, amount=0.002, decimals=6,
            max_slippage_bps=300, entry_reference_price_sol=None,
            public_key=WALLET, require_reference_price=False,
        )
        self.assertEqual(minimum, 970000)

    def test_regular_dex_quote_still_requires_reference_price(self):
        with self.assertRaisesRegex(LiveExecutionError, "jupiter_buy_reference_price_rejected"):
            _validate_dex_buy_economics(
                self._quote(), mint=MINT, amount=0.002, decimals=6,
                max_slippage_bps=300, entry_reference_price_sol=None,
                public_key=WALLET,
            )

    def test_optional_zero_fee_fields_may_be_omitted_by_jupiter(self):
        quote = self._quote()
        for field, payer in (
            ("signatureFeeLamports", "signatureFeePayer"),
            ("prioritizationFeeLamports", "prioritizationFeePayer"),
            ("rentFeeLamports", "rentFeePayer"),
        ):
            quote.pop(field)
            quote.pop(payer)
        minimum = _validate_dex_buy_economics(
            quote, mint=MINT, amount=0.002, decimals=6,
            max_slippage_bps=300, entry_reference_price_sol=None,
            public_key=WALLET, require_reference_price=False,
        )
        self.assertEqual(minimum, 970000)

    def test_missing_fee_amount_with_declared_payer_fails_closed(self):
        quote = self._quote()
        quote.pop("prioritizationFeeLamports")
        with self.assertRaisesRegex(LiveExecutionError, "jupiter_buy_(?:signature_fee_exceeded|priority_fee_exceeded|rent_fee_exceeded)"):
            _validate_dex_buy_economics(
                quote, mint=MINT, amount=0.002, decimals=6,
                max_slippage_bps=300, entry_reference_price_sol=None,
                public_key=WALLET, require_reference_price=False,
            )

    def test_boost_listing_still_enforces_fee_ceiling(self):
        quote = self._quote()
        quote["signatureFeeLamports"] = "50001"
        with self.assertRaisesRegex(LiveExecutionError, "jupiter_buy_(?:signature_fee_exceeded|priority_fee_exceeded|rent_fee_exceeded)"):
            _validate_dex_buy_economics(
                quote, mint=MINT, amount=0.002, decimals=6,
                max_slippage_bps=300, entry_reference_price_sol=None,
                public_key=WALLET, require_reference_price=False,
            )


class PumpBlockhashRefreshTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.wallet = Keypair()
        self.old_hash = Hash.default()
        self.new_hash = Hash.from_string("11111111111111111111111111111111")
        self.message = MessageV0.try_compile(self.wallet.pubkey(), [], [], self.old_hash)
        self.tx = VersionedTransaction(self.message, [self.wallet])

    def test_refresh_replaces_blockhash_and_resigns_wallet_slot(self):
        refreshed = _replace_unsigned_transaction_blockhash(
            bytes(self.tx), str(self.new_hash), self.wallet,
        )
        parsed = VersionedTransaction.from_bytes(refreshed)
        self.assertEqual(parsed.message.recent_blockhash, self.new_hash)
        self.assertNotEqual(parsed.signatures[0], Signature.default())
        self.assertEqual(parsed.signatures[0], self.wallet.sign_message(
            __import__("solders.message", fromlist=["to_bytes_versioned"]).to_bytes_versioned(parsed.message)
        ))

    def test_refresh_refuses_other_existing_signatures(self):
        other = Keypair()
        message = MessageV0.try_compile(
            self.wallet.pubkey(), [], [], self.old_hash,
        )
        # Construct a two-signer message to ensure a non-wallet signature is never reused.
        from solders.instruction import Instruction, AccountMeta
        program = Pubkey.new_unique()
        ix = Instruction(program, b"", [
            AccountMeta(self.wallet.pubkey(), True, True),
            AccountMeta(other.pubkey(), True, False),
        ])
        message = MessageV0.try_compile(self.wallet.pubkey(), [ix], [], self.old_hash)
        signed = VersionedTransaction(message, [self.wallet, other])
        with self.assertRaisesRegex(LiveExecutionError, "pump_blockhash_external_signature_present"):
            _replace_unsigned_transaction_blockhash(bytes(signed), str(self.new_hash), self.wallet)

    async def test_latest_blockhash_rpc_is_used_and_validated(self):
        with patch("sniper_execution._solana_rpc_call", new=AsyncMock(return_value={
            "value": {"blockhash": str(self.new_hash), "lastValidBlockHeight": 12345}
        })) as rpc:
            refreshed = await _refresh_pump_buy_blockhash(bytes(self.tx), self.wallet)
        rpc.assert_awaited_once_with("getLatestBlockhash", [{"commitment": "confirmed"}])
        self.assertEqual(VersionedTransaction.from_bytes(refreshed).message.recent_blockhash, self.new_hash)

    async def test_missing_latest_blockhash_fails_closed(self):
        with patch("sniper_execution._solana_rpc_call", new=AsyncMock(return_value={"value": {}})):
            with self.assertRaisesRegex(LiveExecutionError, "pump_blockhash_refresh_unavailable"):
                await _refresh_pump_buy_blockhash(bytes(self.tx), self.wallet)


class IdenticalRelayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        wallet = Keypair()
        message = MessageV0.try_compile(wallet.pubkey(), [], [], Hash.default())
        self.tx = VersionedTransaction(message, [wallet])
        self.signature = str(self.tx.signatures[0])
        self.payload = {"jsonrpc": "2.0", "id": 1, "method": "sendTransaction",
                        "params": [base64.b64encode(bytes(self.tx)).decode("ascii"),
                                   {"encoding": "base64", "preflightCommitment": "confirmed", "maxRetries": 3}]}
        self.env = {"QUICKNODE_RPC_URL": "https://example.invalid", "QUICKNODE_AUTH_TOKEN": "test"}

    async def test_relay_preserves_exact_payload(self):
        with patch.dict(os.environ, self.env), patch("sniper_execution._QUICKNODE_COOLDOWN_UNTIL", 0.0), patch("sniper_execution.ClientSession") as factory:
            session = factory.return_value.__aenter__.return_value
            session.post = MagicMock()
            response = session.post.return_value.__aenter__.return_value
            response.status = 200
            response.json = AsyncMock(return_value={"result": self.signature})
            self.assertTrue(await _relay_identical_signed_transaction(self.payload, self.signature))
            session.post.assert_called_once_with(self.env["QUICKNODE_RPC_URL"], json=self.payload, headers={"x-token": "test"})
            self.assertIs(session.post.call_args.kwargs["json"], self.payload)

    async def test_relay_rejects_wrong_signature_or_cooldown_before_network(self):
        with patch.dict(os.environ, self.env), patch("sniper_execution._QUICKNODE_COOLDOWN_UNTIL", 0.0), patch("sniper_execution.ClientSession") as factory:
            self.assertFalse(await _relay_identical_signed_transaction(self.payload, "wrong"))
            factory.assert_not_called()
        with patch.dict(os.environ, self.env), patch("sniper_execution._QUICKNODE_COOLDOWN_UNTIL", float("inf")), patch("sniper_execution.ClientSession") as factory:
            self.assertFalse(await _relay_identical_signed_transaction(self.payload, self.signature))
            factory.assert_not_called()

    async def test_relay_rejects_different_rpc_signature(self):
        with patch.dict(os.environ, self.env), patch("sniper_execution._QUICKNODE_COOLDOWN_UNTIL", 0.0), patch("sniper_execution.ClientSession") as factory:
            session = factory.return_value.__aenter__.return_value
            session.post = MagicMock()
            response = session.post.return_value.__aenter__.return_value
            response.status = 200
            response.json = AsyncMock(return_value={"result": "wrong"})
            self.assertFalse(await _relay_identical_signed_transaction(self.payload, self.signature))

    async def test_shrine_relay_only_after_two_missing_statuses(self):
        with patch.dict(os.environ, {"HELIUS_RPC_URL": "https://example.invalid"}), patch("sniper_execution.ClientSession") as factory, patch("sniper_execution.fetch_signature_status", new=AsyncMock(side_effect=[None, None, {"confirmationStatus": "confirmed", "slot": 9, "err": None}])), patch("sniper_execution._relay_identical_signed_transaction", new=AsyncMock(return_value=True)) as relay, patch("sniper_execution.asyncio.sleep", new=AsyncMock()):
            session = factory.return_value.__aenter__.return_value
            session.post = MagicMock()
            response = session.post.return_value.__aenter__.return_value
            response.status = 200
            response.json = AsyncMock(return_value={"result": self.signature})
            result = await _broadcast_signed_transaction_via_rpc(bytes(self.tx), signature=self.signature, side="sell", mint=MINT, provider="shrine")
            self.assertEqual(result["status"], "confirmed")
            relay.assert_awaited_once_with(self.payload, self.signature)


class JupiterSellTests(unittest.IsolatedAsyncioTestCase):
    def test_token_amount_is_converted_to_exact_base_units(self):
        self.assertEqual(_token_amount_to_base_units("123.456789", 6), "123456789")
        self.assertEqual(_token_amount_to_base_units("0.000001", 6), "1")

    def test_versioned_transaction_signs_wallet_at_matching_signer_index(self):
        payer = Keypair()
        wallet = Keypair()
        program = Pubkey.new_unique()
        instruction = Instruction(
            program, b"",
            [
                AccountMeta(payer.pubkey(), is_signer=True, is_writable=True),
                AccountMeta(wallet.pubkey(), is_signer=True, is_writable=False),
            ],
        )
        message = MessageV0.try_compile(payer.pubkey(), [instruction], [], Hash.default())
        unsigned = VersionedTransaction.populate(
            message, [Signature.default() for _ in range(message.header.num_required_signatures)]
        )
        encoded = base64.b64encode(bytes(unsigned)).decode("ascii")
        signed = VersionedTransaction.from_bytes(
            _sign_versioned_transaction(encoded, wallet, "test")
        )
        self.assertEqual(signed.signatures[0], Signature.default())
        self.assertNotEqual(signed.signatures[1], Signature.default())

    async def test_pumpportal_builder_signs_wallet_only_transaction(self):
        wallet = Keypair()
        message = MessageV0.try_compile(wallet.pubkey(), [], [], Hash.default())
        with patch("sniper_execution._build_pumpportal_message", new=AsyncMock(return_value=message)):
            signed_bytes = await _build_signed_pumpportal_transaction(None, {}, wallet)
        signed = VersionedTransaction.from_bytes(signed_bytes)
        self.assertEqual(signed.message.account_keys[0], wallet.pubkey())
        self.assertNotEqual(signed.signatures[0], Signature.default())

    def test_jupiter_transaction_is_partially_signed_by_wallet(self):
        keypair = Keypair()
        message = MessageV0.try_compile(keypair.pubkey(), [], [], Hash.default())
        unsigned = VersionedTransaction.populate(message, [Signature.default()])
        encoded = base64.b64encode(bytes(unsigned)).decode("ascii")
        signed = VersionedTransaction.from_bytes(_sign_jupiter_transaction(encoded, keypair))
        self.assertNotEqual(signed.signatures[0], Signature.default())

    async def test_pump_curve_state_decodes_real_quote_reserves(self):
        pump_program = Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
        raw = bytearray(115)
        raw[:8] = bytes([23, 183, 248, 55, 96, 216, 172, 96])
        raw[8:16] = (100_000).to_bytes(8, "little")
        raw[16:24] = (200_000).to_bytes(8, "little")
        raw[24:32] = (300_000).to_bytes(8, "little")
        raw[32:40] = (400_000).to_bytes(8, "little")
        raw[48] = 0
        raw[81] = 0
        raw[82] = 0
        raw[83:115] = bytes(Pubkey.from_string(WRAPPED_SOL_MINT))
        response = {"value": {
            "owner": str(pump_program),
            "data": [base64.b64encode(bytes(raw)).decode("ascii"), "base64"],
        }}
        with patch("sniper_execution._solana_rpc_call", new=AsyncMock(return_value=response)):
            state = await _get_pump_curve_state(MINT, force_refresh=True)
        self.assertEqual(state["real_quote_reserves"], 400_000)
        self.assertEqual(state["quote_mint"], WRAPPED_SOL_MINT)
        self.assertFalse(state["is_cashback_coin"])

    async def test_pump_sell_v3_min_output_is_used_when_quote_expected_out_is_missing(self):
        payer = Keypair()
        message = MessageV0.try_compile(payer.pubkey(), [], [], Hash.default())
        # Build a small synthetic SellV3 instruction with amount=123 and minSolOutput=1,000,000.
        pump_program = Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
        instruction = CompiledInstruction(
            1, bytes.fromhex("1c92de7726c469d5") + (123).to_bytes(8, "little") + (1_000_000).to_bytes(8, "little"),
            bytes([]),
        )
        message = MessageV0(
            MessageHeader(1, 0, 0), [payer.pubkey(), pump_program],
            Hash.default(), [instruction], [],
        )
        unsigned = VersionedTransaction.populate(message, [Signature.default()])
        order = {"tx": base64.b64encode(bytes(unsigned)).decode("ascii")}
        self.assertEqual(_pump_sell_v3_min_output_lamports(order), Decimal("1000000"))

    async def test_shrine_6024_reserve_guard_keeps_ten_percent_headroom(self):
        order = {"tx": "original-v3", "expectedOut": "840"}
        curve_state = {
            "quote_mint": "11111111111111111111111111111111",
            "real_quote_reserves": 870,
            "is_cashback_coin": False,
            "complete": False,
        }
        with patch("sniper_execution._shrine_get_sell_order", new=AsyncMock(return_value=order)), \
             patch("sniper_execution._simulate_shrine_order", new=AsyncMock(return_value={
                 "ok": False, "error": {"InstructionError": [3, {"Custom": 6024}]},
                 "logs": ["custom program error: 0x1788"],
             })), \
             patch("sniper_execution._get_pump_curve_state", new=AsyncMock(return_value=curve_state)), \
             patch("sniper_execution._pump_sell_v3_min_output_lamports", return_value=Decimal("840")), \
             patch("sniper_execution._prepare_local_trade_order_v2_accounts", new=AsyncMock()) as normalize:
            returned_order, result, modified = await _get_preflighted_shrine_sell_order(
                public_key=WALLET, mint=MINT, amount=10, max_slippage_bps=300,
            )
        self.assertEqual(returned_order, order)
        self.assertFalse(modified)
        self.assertEqual(result["reserve_bound"]["safe_reserve_limit_lamports"], "783.00")
        normalize.assert_not_awaited()

    async def test_shrine_6024_reserve_check_accepts_native_sol_system_program_quote(self):
        order = {"tx": "original-v3", "expectedOut": "1000000"}
        curve_state = {
            "quote_mint": "11111111111111111111111111111111",
            "real_quote_reserves": 500_000,
            "is_cashback_coin": False,
            "complete": False,
        }
        with patch("sniper_execution._shrine_get_sell_order", new=AsyncMock(return_value=order)), \
             patch("sniper_execution._simulate_shrine_order", new=AsyncMock(return_value={
                 "ok": False, "error": {"InstructionError": [3, {"Custom": 6024}]},
                 "logs": ["custom program error: 0x1788"],
             })), \
             patch("sniper_execution._get_pump_curve_state", new=AsyncMock(return_value=curve_state)), \
             patch("sniper_execution._prepare_local_trade_order_v2_accounts", new=AsyncMock()) as normalize:
            returned_order, result, modified = await _get_preflighted_shrine_sell_order(
                public_key=WALLET, mint=MINT, amount=10, max_slippage_bps=300,
            )
        self.assertEqual(returned_order, order)
        self.assertFalse(modified)
        self.assertEqual(result["reserve_bound"]["ratio"], "0.5")
        normalize.assert_not_awaited()

    async def test_shrine_6024_is_classified_as_reserve_bound_before_account_rewrite(self):
        order = {"tx": "original-v3", "expectedOut": "1000000"}
        curve_state = {
            "quote_mint": WRAPPED_SOL_MINT,
            "real_quote_reserves": 500_000,
            "is_cashback_coin": False,
            "complete": False,
        }
        with patch("sniper_execution._shrine_get_sell_order", new=AsyncMock(return_value=order)), \
             patch("sniper_execution._simulate_shrine_order", new=AsyncMock(return_value={
                 "ok": False, "error": {"InstructionError": [3, {"Custom": 6024}]},
                 "logs": ["custom program error: 0x1788"],
             })), \
             patch("sniper_execution._get_pump_curve_state", new=AsyncMock(return_value=curve_state)), \
             patch("sniper_execution._prepare_local_trade_order_v2_accounts", new=AsyncMock()) as normalize:
            returned_order, result, modified = await _get_preflighted_shrine_sell_order(
                public_key=WALLET, mint=MINT, amount=10, max_slippage_bps=300,
            )
        self.assertEqual(returned_order, order)
        self.assertFalse(modified)
        self.assertEqual(result["reserve_bound"]["real_quote_reserves_lamports"], "500000")
        normalize.assert_not_awaited()

    async def test_shrine_sell_preflight_uses_original_v3_when_it_simulates(self):
        order = {"tx": "original-v3"}
        with patch("sniper_execution._shrine_get_sell_order", new=AsyncMock(return_value=order)), \
             patch("sniper_execution._simulate_shrine_order", new=AsyncMock(return_value={"ok": True})) as simulate, \
             patch("sniper_execution._prepare_local_trade_order_v2_accounts", new=AsyncMock()) as normalize:
            result = await simulate_shrine_sell(
                public_key=WALLET, mint=MINT, amount=10,
                max_slippage_bps=300,
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["router"], "shrine")
        simulate.assert_awaited_once_with(order)
        normalize.assert_not_awaited()

    async def test_shrine_sell_preflight_adds_v2_tail_only_after_6024(self):
        original = {"tx": "original-v3"}
        normalized = {"tx": "normalized-v2-tail"}
        with patch("sniper_execution._shrine_get_sell_order", new=AsyncMock(return_value=original)), \
             patch("sniper_execution._simulate_shrine_order", new=AsyncMock(side_effect=[
                 {"ok": False, "error": {"InstructionError": [2, {"Custom": 6024}]}, "logs": ["custom program error: 0x1788"]},
                 {"ok": True},
             ])) as simulate, \
             patch("sniper_execution._get_pump_curve_state", new=AsyncMock(return_value=None)), \
             patch("sniper_execution._prepare_local_trade_order_v2_accounts", new=AsyncMock(return_value=normalized)) as normalize:
            result = await simulate_shrine_sell(
                public_key=WALLET, mint=MINT, amount=10,
                max_slippage_bps=300,
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["router"], "shrine")
        normalize.assert_awaited_once_with(original, mint=MINT, public_key=WALLET, provider="shrine")
        self.assertEqual(simulate.await_count, 2)
        self.assertEqual(simulate.await_args_list[1].args[0], normalized)

    async def test_shrine_sell_preflight_gets_order_and_simulates_without_signing(self):
        order = {"tx": "dGVzdA==", "expectedOut": "1000000"}
        with patch("sniper_execution._shrine_get_sell_order", new=AsyncMock(return_value=order)) as get_order, \
             patch("sniper_execution._prepare_local_trade_order_v2_accounts", new=AsyncMock(return_value=order)) as normalize, \
             patch("sniper_execution._simulate_shrine_order", new=AsyncMock(return_value={"ok": True})) as simulate:
            result = await simulate_shrine_sell(
                public_key=WALLET, mint=MINT, amount=123.456789,
                max_slippage_bps=300,
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["router"], "shrine")
        get_order.assert_awaited_once()
        normalize.assert_not_awaited()
        simulate.assert_awaited_once_with(order)

    async def test_shrine_executor_uses_our_rpc_for_modified_locally_signed_transaction(self):
        keypair = Keypair()
        message = MessageV0.try_compile(keypair.pubkey(), [], [], Hash.default())
        unsigned = VersionedTransaction.populate(message, [Signature.default()])
        order = {"tx": base64.b64encode(bytes(unsigned)).decode("ascii"), "expectedOut": "12345"}
        with patch("sniper_execution.live_execution_enabled", return_value=True), \
             patch("sniper_execution._shrine_get_sell_order", new=AsyncMock(return_value=order)), \
             patch("sniper_execution._prepare_local_trade_order_v2_accounts", new=AsyncMock(return_value=order)), \
             patch("sniper_execution._simulate_shrine_order", new=AsyncMock(return_value={"ok": True})), \
             patch("sniper_execution._broadcast_signed_transaction_via_rpc", new=AsyncMock(return_value={
                 "signature": "5" * 88, "status": "confirmed", "side": "sell", "mint": MINT,
             })) as broadcast:
            result = await execute_shrine_local_trade(
                public_key=str(keypair.pubkey()),
                secret_key_base58=base58.b58encode(bytes(keypair)).decode("ascii"),
                mint=MINT, side="sell", amount=10, max_slippage_bps=300,
            )
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["router"], "shrine")
        self.assertEqual(result["outputAmount"], "12345")
        broadcast.assert_awaited_once()
        self.assertEqual(broadcast.await_args.kwargs["provider"], "shrine")
        self.assertEqual(broadcast.await_args.kwargs["side"], "sell")
        self.assertEqual(broadcast.await_args.kwargs["mint"], MINT)

    async def test_shrine_executor_supports_prelaunch_buy_with_simulation_and_signature_reservation(self):
        keypair = Keypair()
        message = MessageV0.try_compile(keypair.pubkey(), [], [], Hash.default())
        unsigned = VersionedTransaction.populate(message, [Signature.default()])
        order = {"tx": base64.b64encode(bytes(unsigned)).decode("ascii"), "expectedOut": "12345"}
        simulation = {
            "ok": True,
            "preBalances": [10_000_000_000],
            "postBalances": [9_997_000_000],
            "preTokenBalances": [],
            "postTokenBalances": [{
                "mint": MINT, "owner": str(keypair.pubkey()),
                "uiTokenAmount": {"amount": "1000"},
            }],
        }
        reserve = AsyncMock()
        with patch("sniper_execution.live_execution_enabled", return_value=True), \
             patch("sniper_execution._shrine_get_buy_order", new=AsyncMock(return_value=order)), \
             patch("sniper_execution._simulate_shrine_order", new=AsyncMock(return_value=simulation)), \
             patch("sniper_execution._broadcast_signed_transaction_via_rpc", new=AsyncMock(return_value={
                 "signature": "5" * 88, "status": "confirmed", "side": "buy", "mint": MINT,
             })) as broadcast:
            result = await execute_shrine_local_trade(
                public_key=str(keypair.pubkey()),
                secret_key_base58=base58.b58encode(bytes(keypair)).decode("ascii"),
                mint=MINT, side="buy", amount=0.002, max_slippage_bps=300,
                priority_fee_sol=0.000001, before_broadcast=reserve,
            )
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["executionRoute"], "shrine")
        reserve.assert_awaited_once()
        self.assertEqual(reserve.await_args.args[2], "shrine")
        broadcast.assert_awaited_once()
        self.assertEqual(broadcast.await_args.kwargs["side"], "buy")

    async def test_shrine_executor_rejects_buy_simulation_without_token_output(self):
        keypair = Keypair()
        message = MessageV0.try_compile(keypair.pubkey(), [], [], Hash.default())
        unsigned = VersionedTransaction.populate(message, [Signature.default()])
        order = {"tx": base64.b64encode(bytes(unsigned)).decode("ascii")}
        simulation = {
            "ok": True, "preBalances": [10_000_000_000],
            "postBalances": [9_998_000_000], "preTokenBalances": [],
            "postTokenBalances": [],
        }
        with patch("sniper_execution.live_execution_enabled", return_value=True), \
             patch("sniper_execution._shrine_get_buy_order", new=AsyncMock(return_value=order)), \
             patch("sniper_execution._simulate_shrine_order", new=AsyncMock(return_value=simulation)), \
             patch("sniper_execution._broadcast_signed_transaction_via_rpc", new=AsyncMock()) as broadcast:
            with self.assertRaises(LiveExecutionError):
                await execute_shrine_local_trade(
                    public_key=str(keypair.pubkey()),
                    secret_key_base58=base58.b58encode(bytes(keypair)).decode("ascii"),
                    mint=MINT, side="buy", amount=0.002, max_slippage_bps=300,
                    priority_fee_sol=0.000001,
                )
        broadcast.assert_not_awaited()

    async def test_shrine_executor_stays_disabled_when_global_live_switch_is_off(self):
        with patch.dict(os.environ, {"SNIPER_LIVE_TRADING_ENABLED": "false"}):
            with self.assertRaises(LiveExecutionDisabled):
                await execute_shrine_local_trade(
                    public_key=WALLET, secret_key_base58="invalid",
                    mint=MINT, side="sell", amount=1,
                    max_slippage_bps=300,
                )

    async def test_jupiter_second_failure_requires_confirmed_chain_evidence(self):
        wallet = Keypair()
        messages = [
            MessageV0.try_compile(wallet.pubkey(), [], [], Hash.new_unique())
            for _ in range(2)
        ]
        orders = [
            {"transaction": base64.b64encode(bytes(VersionedTransaction.populate(
                message, [Signature.default()]
            ))).decode("ascii"), "requestId": str(i)}
            for i, message in enumerate(messages)
        ]
        signatures = [str(VersionedTransaction(message, [wallet]).signatures[0]) for message in messages]
        for commitment, expected in (("processed", "unknown"), ("confirmed", "failed")):
            with self.subTest(commitment=commitment):
                contexts = []
                for signature in signatures:
                    response = MagicMock(status=200)
                    response.json = AsyncMock(return_value={"status": "Failed", "code": 6001, "signature": signature})
                    context = MagicMock()
                    context.__aenter__ = AsyncMock(return_value=response)
                    context.__aexit__ = AsyncMock(return_value=None)
                    contexts.append(context)
                session = MagicMock()
                session.post.side_effect = contexts
                session_context = MagicMock()
                session_context.__aenter__ = AsyncMock(return_value=session)
                session_context.__aexit__ = AsyncMock(return_value=None)
                chain = AsyncMock(side_effect=[
                    {"confirmationStatus": "confirmed", "err": {"InstructionError": [0, "Custom"]}, "slot": 101},
                    {"confirmationStatus": commitment, "err": {"InstructionError": [0, "Custom"]}, "slot": 102},
                ])
                with patch("sniper_execution.live_execution_enabled", return_value=True), \
                     patch("sniper_execution._jupiter_api_key", return_value="test"), \
                     patch("sniper_execution._jupiter_get_order", new=AsyncMock(side_effect=orders)), \
                     patch("sniper_execution._simulate_jupiter_order", new=AsyncMock(return_value={"ok": True})), \
                     patch("sniper_execution.ClientSession", return_value=session_context), \
                     patch("sniper_execution.fetch_signature_status", new=chain):
                    result = await execute_jupiter_local_trade(
                        public_key=str(wallet.pubkey()), secret_key_base58=str(wallet),
                        mint=MINT, side="sell", amount=1, max_slippage_bps=300,
                    )
                self.assertEqual(result["status"], expected)
                self.assertEqual(result["signature"], signatures[1])
                self.assertEqual(result["errorCode"], "confirmed_sell_chain_failure" if expected == "failed" else "jupiter_sell_retry_chain_outcome_unverified")
                self.assertEqual(session.post.call_count, 2)
                self.assertEqual(chain.await_count, 2)

    async def test_jupiter_failed_sell_requires_chain_proof_for_terminal_status(self):
        wallet = Keypair()
        message = MessageV0.try_compile(wallet.pubkey(), [], [], Hash.new_unique())
        order = {
            "transaction": base64.b64encode(bytes(VersionedTransaction.populate(
                message, [Signature.default()]
            ))).decode("ascii"),
            "requestId": "request-6024",
            "router": "metis",
        }
        signature = str(VersionedTransaction(message, [wallet]).signatures[0])
        for chain_state, expected in (
            ({"confirmationStatus": "confirmed", "err": None, "slot": 201}, "confirmed"),
            ({"confirmationStatus": "confirmed", "err": {"InstructionError": [0, "Custom"]}, "slot": 202}, "failed"),
            ({"confirmationStatus": "processed", "err": None, "slot": 203}, "unknown"),
            (None, "unknown"),
        ):
            with self.subTest(expected=expected, chain_state=chain_state):
                response = MagicMock(status=200)
                response.json = AsyncMock(return_value={
                    "status": "Failed", "code": 6024, "signature": signature,
                    "totalInputAmount": "1000", "totalOutputAmount": "900",
                })
                context = MagicMock()
                context.__aenter__ = AsyncMock(return_value=response)
                context.__aexit__ = AsyncMock(return_value=None)
                session = MagicMock()
                session.post.return_value = context
                session_context = MagicMock()
                session_context.__aenter__ = AsyncMock(return_value=session)
                session_context.__aexit__ = AsyncMock(return_value=None)
                chain = AsyncMock(return_value=chain_state)
                with (
                    patch("sniper_execution.live_execution_enabled", return_value=True),
                    patch("sniper_execution._jupiter_api_key", return_value="test"),
                    patch("sniper_execution._jupiter_get_order", new=AsyncMock(return_value=order)),
                    patch("sniper_execution._simulate_jupiter_order", new=AsyncMock(return_value={"ok": True})),
                    patch("sniper_execution.ClientSession", return_value=session_context),
                    patch("sniper_execution.fetch_signature_status", new=chain),
                ):
                    result = await execute_jupiter_local_trade(
                        public_key=str(wallet.pubkey()), secret_key_base58=str(wallet),
                        mint=MINT, side="sell", amount=1, max_slippage_bps=300,
                    )
                self.assertEqual(result["status"], expected)
                self.assertEqual(result["signature"], signature)
                self.assertEqual(chain.await_count, 1)
                if expected == "failed":
                    self.assertEqual(result["errorCode"], "confirmed_sell_chain_failure")
                elif expected == "unknown":
                    self.assertEqual(result["errorCode"], "jupiter_sell_chain_outcome_unverified")
                else:
                    self.assertIsNone(result["errorCode"])

    async def test_jupiter_sell_preflight_gets_order_and_simulates_without_signing(self):
        order = {
            "transaction": "dGVzdA==",
            "requestId": "request-123",
            "inAmount": "123456789",
            "outAmount": "1000000",
            "router": "metis",
        }
        with patch("sniper_execution._get_mint_decimals", new=AsyncMock(return_value=6)), \
             patch("sniper_execution._jupiter_get_order", new=AsyncMock(return_value=order)) as get_order, \
             patch("sniper_execution._simulate_jupiter_order", new=AsyncMock(return_value={"ok": True})) as simulate:
            result = await simulate_jupiter_sell(
                public_key=WALLET, mint=MINT, amount=123.456789,
                max_slippage_bps=300,
            )
        self.assertTrue(result["ok"])
        get_order.assert_awaited_once_with(
            public_key=WALLET, mint=MINT, amount=123.456789,
            max_slippage_bps=300,
            priority_fee_sol=None,
            verified_token_decimals=None,
        )
        simulate.assert_awaited_once_with(order)

    async def test_jupiter_sell_uses_verified_token_decimals_without_rpc_supply_lookup(self):
        order = {
            "inputMint": MINT, "outputMint": WRAPPED_SOL_MINT,
            "inAmount": "123456789", "outAmount": "1000000",
            "otherAmountThreshold": "970000", "requestId": "request-verified-decimals",
            "router": "metis",
        }
        with patch("sniper_execution._solana_rpc_call", new=AsyncMock(side_effect=AssertionError("RPC should not be called"))), \
             patch("sniper_execution._jupiter_get_order", new=AsyncMock(return_value=order)) as get_order, \
             patch("sniper_execution._simulate_jupiter_order", new=AsyncMock(return_value={"ok": True})):
            result = await simulate_jupiter_sell(
                public_key=WALLET, mint=MINT, amount=123.456789,
                max_slippage_bps=300, verified_token_decimals=6,
            )
        self.assertTrue(result["ok"])
        get_order.assert_awaited_once_with(
            public_key=WALLET, mint=MINT, amount=123.456789,
            max_slippage_bps=300, priority_fee_sol=None,
            verified_token_decimals=6,
        )

    async def test_jupiter_executor_stays_disabled_when_global_live_switch_is_off(self):
        with patch.dict(os.environ, {"SNIPER_LIVE_TRADING_ENABLED": "false"}):
            with self.assertRaises(LiveExecutionDisabled):
                await execute_jupiter_local_trade(
                    public_key=WALLET, secret_key_base58="invalid",
                    mint=MINT, side="sell", amount=1,
                    max_slippage_bps=300,
                )


class SniperExecutionTests(unittest.TestCase):
    def test_buy_request_uses_sol_amount_and_auto_routes_to_current_pool(self):
        payload = build_pumpportal_trade_request(
            public_key=WALLET, mint=MINT, side="buy", amount=0.01,
            max_slippage_bps=300, priority_fee_sol=0.000001,
        )
        self.assertEqual(payload["action"], "buy")
        self.assertEqual(payload["denominatedInSol"], "true")
        self.assertNotIn("pool", payload)
        self.assertEqual(payload["slippage"], 3.0)

    def test_builder_accepts_explicit_supported_pool(self):
        payload = build_pumpportal_trade_request(
            public_key=WALLET, mint=MINT, side="sell", amount=1000,
            max_slippage_bps=500, priority_fee_sol=0, pool="raydium",
        )
        self.assertEqual(payload["pool"], "raydium")
        pump_amm = build_pumpportal_trade_request(
            public_key=WALLET, mint=MINT, side="buy", amount=0.002,
            max_slippage_bps=300, priority_fee_sol=0.000001, pool="pump-amm",
        )
        self.assertEqual(pump_amm["pool"], "pump-amm")

    def test_builder_rejects_unknown_pool(self):
        with self.assertRaises(ValueError):
            build_pumpportal_trade_request(
                public_key=WALLET, mint=MINT, side="buy", amount=0.01,
                max_slippage_bps=300, priority_fee_sol=0, pool="unknown-dex",
            )

    def test_sell_request_uses_token_amount(self):
        payload = build_pumpportal_trade_request(
            public_key=WALLET, mint=MINT, side="sell", amount=1000,
            max_slippage_bps=500, priority_fee_sol=0,
        )
        self.assertEqual(payload["denominatedInSol"], "false")

    def test_rejects_invalid_amount_slippage_and_mint(self):
        with self.assertRaises(ValueError):
            build_pumpportal_trade_request(
                public_key=WALLET, mint=MINT, side="buy", amount=0,
                max_slippage_bps=300, priority_fee_sol=0,
            )
        with self.assertRaises(ValueError):
            build_pumpportal_trade_request(
                public_key=WALLET, mint="bad", side="buy", amount=0.01,
                max_slippage_bps=300, priority_fee_sol=0,
            )
        with self.assertRaises(ValueError):
            build_pumpportal_trade_request(
                public_key=WALLET, mint=MINT, side="buy", amount=0.01,
                max_slippage_bps=6000, priority_fee_sol=0,
            )

    def test_signature_status_requires_definitive_confirmation(self):
        self.assertIsNone(classify_signature_status(None))
        self.assertIsNone(classify_signature_status({"confirmationStatus": "processed", "err": None}))
        self.assertIsNone(classify_signature_status({"confirmationStatus": "processed", "err": {"InstructionError": [0, "Custom"]}}))
        self.assertIsNone(classify_signature_status({"err": {"InstructionError": [0, "Custom"]}}))
        self.assertEqual(classify_signature_status({"confirmationStatus": "confirmed", "err": None}), "confirmed")
        self.assertEqual(classify_signature_status({"confirmationStatus": "finalized", "err": None}), "confirmed")
        self.assertEqual(classify_signature_status({"confirmationStatus": "confirmed", "err": {"InstructionError": [0, "Custom"]}}), "failed")

    def test_trade_confirmation_uses_shared_rpc_failover(self):
        from pathlib import Path
        source = Path("sniper_execution.py").read_text(encoding="utf-8")
        self.assertIn('os.getenv("HELIUS_RPC_URL"', source)
        self.assertIn('os.getenv("QUICKNODE_RPC_URL"', source)
        self.assertIn('status = await fetch_signature_status(signature)', source)
        self.assertIn('searchTransactionHistory', source)

    def test_read_rpc_has_public_mainnet_fallback_but_broadcast_path_is_separate(self):
        from pathlib import Path
        source = Path("sniper_execution.py").read_text(encoding="utf-8")
        self.assertIn('https://api.mainnet-beta.solana.com', source)
        self.assertIn('read-only last resort', source)
        self.assertIn('method == "getSignatureStatuses"', source)
        self.assertIn('_solana_rpc_call(\n                "getTransaction"', source)

    def test_send_transaction_rejection_logs_bounded_rpc_details(self):
        from pathlib import Path
        source = Path("sniper_execution.py").read_text(encoding="utf-8")
        self.assertIn('rpc_error = rpc_result.get("error")', source)
        self.assertIn('raw_code = rpc_error.get("code")', source)
        self.assertIn('raw_message = rpc_error.get("message")', source)
        self.assertIn('[:240]', source)
        self.assertIn('solana_transaction_rejected_" + safe_code', source)
        self.assertNotIn('log.warning("Solana RPC rejected signed trade: HTTP %s", response.status)', source)

    def test_ambiguous_broadcast_keeps_locally_derived_signature_for_reconciliation(self):
        from pathlib import Path
        source = Path("sniper_execution.py").read_text(encoding="utf-8")
        self.assertIn("signed_transaction = VersionedTransaction.from_bytes(signed_bytes)", source)
        self.assertIn("local_signature = str(signed_transaction.signatures[0])", source)
        self.assertIn('"status": "unknown", "errorCode": "broadcast_response_unknown"', source)
        self.assertIn('"signature": local_signature', source)

    def test_pump_sell_retry_429_and_5xx_keep_signature_unknown(self):
        from pathlib import Path
        source = Path("sniper_execution.py").read_text(encoding="utf-8")
        self.assertIn('if retry_http == 429 or retry_http >= 500:', source)
        self.assertIn('"signature": local_signature, "status": "unknown", "errorCode": "sell_retry_broadcast_outcome_unknown"', source)
        self.assertIn('if retry_code == -32003:', source)
        self.assertNotIn('"signature": None, "status": "failed", "errorCode": "sell_retry_rpc_unavailable"', source)

    def test_pump_buy_6002_requotes_once_without_widening_slippage(self):
        source = Path(__file__).resolve().parents[1].joinpath("sniper_execution.py").read_text(encoding="utf-8")
        self.assertIn('"Error Number: 6002"', source)
        self.assertIn('"custom program error: 0x1772"', source)
        self.assertIn('retry_stale_quote = (side == "sell" and overflow_6024)', source)
        self.assertIn('"buy_relay_outcome_unverified"', source)
        self.assertIn('retry_signed = await _build_signed_pumpportal_transaction(session, trade_request, keypair)', source)
        self.assertIn('"slippage": max_slippage_bps / 100', source)
        self.assertIn('pump_buy_cost_simulation_rejected_6002', source)
        self.assertIn('Pump BUY cost simulation rejected stale quote (6002); rebuilding once at unchanged slippage', source)
        self.assertIn('solana_" + side + "_fresh_quote_retry_rejected_', source)

    def test_pump_sell_6024_requotes_once_without_widening_slippage(self):
        from pathlib import Path
        source = Path("sniper_execution.py").read_text(encoding="utf-8")
        self.assertIn("Pump %s preflight rejection; rebuilding once with a fresh quote at unchanged slippage", source)
        self.assertIn("retry_signed = await _build_signed_pumpportal_transaction(session, trade_request, keypair)", source)
        self.assertIn("fresh_quote_retry_accepted", source)
        self.assertIn('"slippage": max_slippage_bps / 100', source)
        self.assertIn("pump_program_overflow_6024_after_fresh_quote", source)
        self.assertNotIn("solana_sell_quote_stale_after_retry", source)

    def test_pumpportal_router_instruction_adds_v2_pda_before_signing(self):
        from pathlib import Path
        source = Path("sniper_execution.py").read_text(encoding="utf-8")
        self.assertIn('router_program = "FAdo9NCw1ssek6Z6yeWzWjhLVsr8uiCwcWNUnKgzTnHe"', source)
        self.assertIn("PumpPortal router instruction side=%s mint=%s discriminator=%s accounts=%s account_map=%s", source)
        self.assertIn("_append_pump_v2_remaining_account(", source)
        self.assertLess(source.index("_append_pump_v2_remaining_account(", source.index("async def _build_pumpportal_message")), source.index("return message", source.index("async def _build_pumpportal_message")))
        self.assertIn("await _resolve_message_v0_account_keys(message)", source)
        self.assertIn("message = await _build_pumpportal_message(session, trade_request, keypair.pubkey())", source)

    def test_pumpportal_uses_configured_https_trade_local_endpoint(self):
        from pathlib import Path
        source = Path("sniper_execution.py").read_text(encoding="utf-8")
        self.assertIn('os.getenv("PUMPPORTAL_TRADE_LOCAL_URL", PUMPPORTAL_LOCAL_URL)', source)
        self.assertIn('raise LiveExecutionError("pumpportal_trade_local_url_invalid")', source)


    def test_pumpportal_auto_build_keeps_default_pool_fallback_before_signing(self):
        from pathlib import Path
        source = Path("sniper_execution.py").read_text(encoding="utf-8")
        builder = source[source.index("async def _build_pumpportal_message"):source.index("async def _build_unsigned_pumpportal_transaction")]
        self.assertIn('trade_request.get("action") in {"buy", "sell"} and "pool" not in trade_request', builder)
        self.assertIn('"pool": "raydium"', builder)
        execution = source[source.index("async def execute_pumpportal_local_trade"):]
        self.assertIn('pre_launch_entry and side == "buy"', execution)
        self.assertIn('"pool": "pump-amm"', execution)
        self.assertIn('"pool": "auto"', execution)
        self.assertIn("only after the normal pump route has failed", execution)
        self.assertIn("documented auto-pool fallback", execution)
        self.assertNotIn('"raydium-cpmm"', builder)

    def test_pumpportal_http_status_is_preserved_in_prebroadcast_buy_error(self):
        from pathlib import Path
        execution = Path("sniper_execution.py").read_text(encoding="utf-8")
        engine = Path("sniper_live_engine.py").read_text(encoding="utf-8")
        self.assertIn('raise LiveExecutionError(f"pumpportal_http_{int(status)}")', execution)
        self.assertIn('error_code.startswith("pumpportal_http_")', execution)
        self.assertIn('"buy_prebroadcast_" + error_code', execution)
        self.assertIn('startswith("buy_prebroadcast_pumpportal_http_")', engine)


    def test_pumpportal_retries_form_encoded_request_after_json_400(self):
        from pathlib import Path
        source = Path("sniper_execution.py").read_text(encoding="utf-8")
        builder = source[source.index("async def _build_pumpportal_message"):source.index("async def _build_unsigned_pumpportal_transaction")]
        self.assertIn("if status == 400:", builder)
        self.assertIn("form_payload=trade_request", builder)
        self.assertIn('application/x-www-form-urlencoded', source)
        self.assertIn("status, content_type, detail", builder)

    def test_pumpportal_retries_only_transient_unsigned_build_failures_once(self):
        from pathlib import Path
        source = Path("sniper_execution.py").read_text(encoding="utf-8")
        helper = source[source.index("async def _pumpportal_post_unsigned"):source.index("async def _build_pumpportal_message")]
        self.assertIn("for attempt in range(2):", helper)
        self.assertIn("{429, 500, 502, 503, 504}", helper)
        self.assertIn('response.headers.get("Retry-After")', helper)
        self.assertIn("asyncio.sleep(delay)", helper)
        self.assertIn("async def _build_pumpportal_message", source)
        self.assertNotIn("sendTransaction", helper)


    def test_read_only_sell_simulation_uses_sigverify_false_and_never_broadcasts(self):
        async def run():
            with patch("sniper_execution._build_unsigned_pumpportal_transaction", new=AsyncMock(return_value=b"unsigned-tx")) as build:
                with patch("sniper_execution._solana_rpc_call", new=AsyncMock(return_value={
                    "value": {"err": {"InstructionError": [0, "Custom"]}, "logs": ["program log"], "unitsConsumed": 123}
                })) as rpc:
                    result = await simulate_pumpportal_sell(
                        public_key=WALLET, mint=MINT, amount=12.5,
                        max_slippage_bps=300, priority_fee_sol=0.000001,
                    )
            self.assertFalse(result["ok"])
            self.assertEqual(result["logs"], ["program log"])
            build.assert_awaited_once()
            args = rpc.await_args.args
            self.assertEqual(args[0], "simulateTransaction")
            config = args[1][1]
            self.assertFalse(config["sigVerify"])
            self.assertTrue(config["replaceRecentBlockhash"])
            self.assertNotIn("sendTransaction", str(args))
        asyncio.run(run())

    def test_unsigned_transaction_builder_uses_zero_signature_slots(self):
        from pathlib import Path
        source = Path("sniper_execution.py").read_text(encoding="utf-8")
        builder = source[source.index("async def _build_unsigned_pumpportal_transaction"):source.index("async def _build_signed_pumpportal_transaction")]
        self.assertIn("Signature.default()", builder)
        self.assertIn("VersionedTransaction.populate(message, signatures)", builder)
        self.assertNotIn("Keypair", builder)
        self.assertNotIn("sendTransaction", builder)

    def test_shrine_unsigned_sell_order_gets_only_bonding_curve_v2_tail(self):
        async def run():
            payer = Pubkey.new_unique()
            pump = Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
            token_account = Pubkey.new_unique()
            uva, _ = Pubkey.find_program_address([b"user_volume_accumulator", bytes(payer)], pump)
            message = MessageV0(
                MessageHeader(1, 0, 0), [payer, pump, token_account, uva],
                Hash.default(), [CompiledInstruction(1, b"sell-v3", bytes([0, 2, 3]))], [],
            )
            unsigned = VersionedTransaction.populate(message, [Signature.default()])
            order = {"tx": base64.b64encode(bytes(unsigned)).decode("ascii")}
            with patch("sniper_execution._resolve_message_v0_account_keys", new=AsyncMock(return_value=list(message.account_keys))):
                updated_order = await _prepare_local_trade_order_v2_accounts(
                    order, mint=MINT, public_key=str(payer), provider="shrine",
                )
            updated_tx = VersionedTransaction.from_bytes(base64.b64decode(updated_order["tx"]))
            accounts = list(bytes(updated_tx.message.instructions[0].accounts))
            curve_v2, _ = Pubkey.find_program_address(
                [b"bonding-curve-v2", bytes(Pubkey.from_string(MINT))], pump
            )
            fee_recipient = Pubkey.from_string("2aSWZ3QXsNLVVBr1UB1HxSw7sqMRR2pv2qa5ohsTi5Gp")
            self.assertEqual(str(updated_tx.message.account_keys[accounts[-2]]), str(curve_v2))
            self.assertEqual(str(updated_tx.message.account_keys[accounts[-1]]), str(fee_recipient))
            self.assertEqual(accounts.count(3), 1)
            self.assertEqual(updated_tx.signatures, [Signature.default()])
        asyncio.run(run())

    def test_pump_sell_appends_only_bonding_curve_v2_after_fixed_user_volume_accumulator(self):
        payer = Pubkey.new_unique()
        router = Pubkey.from_string("FAdo9NCw1ssek6Z6yeWzWjhLVsr8uiCwcWNUnKgzTnHe")
        pump = Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
        uva, _ = Pubkey.find_program_address([b"user_volume_accumulator", bytes(payer)], pump)
        message = MessageV0(
            MessageHeader(1, 0, 0),
            [payer, router, pump, uva],
            Hash.default(),
            [CompiledInstruction(1, b"router-data", bytes([0, 2, 3]))],
            [],
        )
        updated = _append_pump_v2_remaining_account(message, MINT, user=payer)
        curve_v2, _ = Pubkey.find_program_address(
            [b"bonding-curve-v2", bytes(Pubkey.from_string(MINT))], pump
        )
        accounts = list(bytes(updated.instructions[0].accounts))
        fee_recipient = Pubkey.from_string("2aSWZ3QXsNLVVBr1UB1HxSw7sqMRR2pv2qa5ohsTi5Gp")
        self.assertEqual(str(updated.account_keys[accounts[-2]]), str(curve_v2))
        self.assertEqual(str(updated.account_keys[accounts[-1]]), str(fee_recipient))
        self.assertEqual(accounts.count(3), 1)
        fee_recipient_index = accounts[-1]
        self.assertLess(fee_recipient_index, len(updated.account_keys) - updated.header.num_readonly_unsigned_accounts)
        self.assertEqual(updated.header.num_readonly_unsigned_accounts, 1)

    def test_pump_sell_fails_closed_when_fixed_user_volume_accumulator_is_missing(self):
        payer = Pubkey.new_unique()
        router = Pubkey.from_string("FAdo9NCw1ssek6Z6yeWzWjhLVsr8uiCwcWNUnKgzTnHe")
        pump = Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
        message = MessageV0(
            MessageHeader(1, 0, 1), [payer, router, pump], Hash.default(),
            [CompiledInstruction(1, b"router-data", bytes([0, 2]))], [],
        )
        with self.assertRaisesRegex(Exception, "pump_v2_user_volume_accumulator_missing"):
            _append_pump_v2_remaining_account(message, MINT, user=payer)

    def test_pumpswap_sell_appends_pool_v2_without_guessing_cashback_accounts(self):
        payer = Pubkey.new_unique()
        router = Pubkey.from_string("FAdo9NCw1ssek6Z6yeWzWjhLVsr8uiCwcWNUnKgzTnHe")
        amm = Pubkey.from_string("pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA")
        message = MessageV0(
            MessageHeader(1, 0, 0),
            [payer, router, amm],
            Hash.default(),
            [CompiledInstruction(1, b"router-data", bytes([0, 2]))],
            [],
        )
        updated = _append_pump_v2_remaining_account(message, MINT, user=payer)
        pool_v2, _ = Pubkey.find_program_address(
            [b"pool-v2", bytes(Pubkey.from_string(MINT))], amm
        )
        accounts = list(bytes(updated.instructions[0].accounts))
        self.assertEqual(str(updated.account_keys[accounts[-1]]), str(pool_v2))
        self.assertEqual(updated.header.num_readonly_unsigned_accounts, 1)

    def test_pump_v2_addition_is_idempotent_when_pda_already_in_static_keys(self):
        payer = Pubkey.new_unique()
        router = Pubkey.from_string("FAdo9NCw1ssek6Z6yeWzWjhLVsr8uiCwcWNUnKgzTnHe")
        pump = Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
        uva, _ = Pubkey.find_program_address([b"user_volume_accumulator", bytes(payer)], pump)
        pda, _ = Pubkey.find_program_address([b"bonding-curve-v2", bytes(Pubkey.from_string(MINT))], pump)
        message = MessageV0(
            MessageHeader(1, 0, 1), [payer, router, pump, uva, pda],
            Hash.default(), [CompiledInstruction(1, b"router-data", bytes([0, 2, 3]))], [],
        )
        updated = _append_pump_v2_remaining_account(message, MINT, user=payer)
        accounts = list(bytes(updated.instructions[0].accounts))
        self.assertEqual(str(updated.account_keys[accounts[-2]]), str(pda))
        self.assertEqual(str(updated.account_keys[accounts[-1]]), "2aSWZ3QXsNLVVBr1UB1HxSw7sqMRR2pv2qa5ohsTi5Gp")
        self.assertEqual(accounts.count(3), 1)

    def test_pump_v2_pda_reuses_existing_alt_index_without_duplicate_static_key(self):
        payer = Pubkey.new_unique()
        router = Pubkey.from_string("FAdo9NCw1ssek6Z6yeWzWjhLVsr8uiCwcWNUnKgzTnHe")
        pump = Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
        uva, _ = Pubkey.find_program_address([b"user_volume_accumulator", bytes(payer)], pump)
        pda, _ = Pubkey.find_program_address([b"bonding-curve-v2", bytes(Pubkey.from_string(MINT))], pump)
        table_key = Pubkey.new_unique()
        message = MessageV0(
            MessageHeader(1, 0, 1), [payer, router, pump],
            Hash.default(), [CompiledInstruction(1, b"router-data", bytes([0, 2, 3]))],
            [MessageAddressTableLookup(table_key, bytes([0]), bytes([1]))],
        )
        updated = _append_pump_v2_remaining_account(
            message, MINT, [payer, router, pump, uva, pda], user=payer
        )
        self.assertEqual(len(updated.account_keys), len(message.account_keys) + 1)
        resolved_updated = list(updated.account_keys) + [uva, pda]
        tail = list(bytes(updated.instructions[0].accounts))[-2:]
        self.assertEqual(str(resolved_updated[tail[0]]), str(pda))
        self.assertEqual(str(resolved_updated[tail[1]]), "2aSWZ3QXsNLVVBr1UB1HxSw7sqMRR2pv2qa5ohsTi5Gp")

    def test_v0_account_key_expansion_uses_writable_then_readonly_lookup_order(self):
        payer = Pubkey.new_unique()
        table_key = Pubkey.new_unique()
        addresses = [Pubkey.new_unique() for _ in range(3)]
        message = MessageV0(
            MessageHeader(1, 0, 0),
            [payer],
            Hash.default(),
            [CompiledInstruction(0, b"router-data", bytes([0, 1, 2, 3]))],
            [MessageAddressTableLookup(table_key, bytes([2, 0]), bytes([1]))],
        )
        expanded = _expand_message_v0_account_keys(message, {str(table_key): addresses})
        self.assertEqual(expanded, [payer, addresses[2], addresses[0], addresses[1]])
        self.assertEqual(
            [str(expanded[index]) for index in bytes(message.instructions[0].accounts)],
            [str(payer), str(addresses[2]), str(addresses[0]), str(addresses[1])],
        )

    def test_v0_account_key_expansion_rejects_missing_or_invalid_lookup_indexes(self):
        payer = Pubkey.new_unique()
        table_key = Pubkey.new_unique()
        message = MessageV0(
            MessageHeader(1, 0, 0), [payer], Hash.default(), [],
            [MessageAddressTableLookup(table_key, bytes([2]), bytes([]))],
        )
        with self.assertRaisesRegex(Exception, "address_lookup_table_unavailable"):
            _expand_message_v0_account_keys(message, {})
        with self.assertRaisesRegex(Exception, "address_lookup_table_index_out_of_range"):
            _expand_message_v0_account_keys(message, {str(table_key): [Pubkey.new_unique()]})


    def test_pump_v2_existing_alt_accounts_append_only_curve_v2(self):
        payer = Pubkey.new_unique()
        router = Pubkey.from_string("FAdo9NCw1ssek6Z6yeWzWjhLVsr8uiCwcWNUnKgzTnHe")
        pump = Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
        uva, _ = Pubkey.find_program_address([b"user_volume_accumulator", bytes(payer)], pump)
        curve_v2, _ = Pubkey.find_program_address([b"bonding-curve-v2", bytes(Pubkey.from_string(MINT))], pump)
        table_key = Pubkey.new_unique()
        message = MessageV0(
            MessageHeader(1, 0, 1), [payer, router, pump],
            Hash.default(), [CompiledInstruction(1, b"router-data", bytes([0, 3, 2]))],
            [MessageAddressTableLookup(table_key, bytes([0]), bytes([1, 2]))],
        )
        resolved = [payer, router, pump, uva, curve_v2]
        updated = _append_pump_v2_remaining_account(message, MINT, resolved, user=payer)
        tail = list(bytes(updated.instructions[0].accounts))[-2:]
        resolved_updated = list(updated.account_keys) + [uva, curve_v2]
        self.assertEqual(str(resolved_updated[tail[0]]), str(curve_v2))
        self.assertEqual(str(resolved_updated[tail[1]]), "2aSWZ3QXsNLVVBr1UB1HxSw7sqMRR2pv2qa5ohsTi5Gp")
        repeated = _append_pump_v2_remaining_account(
            updated, MINT, resolved_updated, user=payer
        )
        self.assertEqual(bytes(repeated.instructions[0].accounts), bytes(updated.instructions[0].accounts))

    def test_code_readiness_is_separate_from_global_live_kill_switch(self):
        with patch.dict(os.environ, {
            "HELIUS_RPC_URL": "https://rpc.example.invalid",
            "PUMPPORTAL_TRADE_LOCAL_URL": "https://trade.example.invalid",
            "SNIPER_LIVE_TRADING_ENABLED": "false",
        }, clear=True):
            self.assertTrue(live_execution_ready())
            self.assertFalse(live_execution_enabled())

    def test_execution_rpc_preflight_requires_a_valid_slot(self):
        with patch("sniper_execution._solana_rpc_call", new=AsyncMock(return_value=123456)):
            self.assertTrue(asyncio.run(check_execution_rpc()))
        with patch("sniper_execution._solana_rpc_call", new=AsyncMock(return_value=None)):
            self.assertFalse(asyncio.run(check_execution_rpc()))
        with patch("sniper_execution._solana_rpc_call", new=AsyncMock(side_effect=RuntimeError("offline"))):
            self.assertFalse(asyncio.run(check_execution_rpc()))

    def test_execution_rpc_preflight_falls_back_when_getslot_is_restricted(self):
        async def rpc(method, params):
            if method == "getSlot":
                raise RuntimeError("method restricted")
            self.assertEqual(method, "getMultipleAccounts")
            self.assertEqual(params[0], ["SysvarRent111111111111111111111111111111111"])
            return {"value": [{
                "owner": "Sysvar1111111111111111111111111111111111111",
                "executable": False,
                "lamports": 1,
                "data": ["", "base64"],
            }]}
        with patch("sniper_execution._solana_rpc_call", new=rpc):
            self.assertTrue(asyncio.run(check_execution_rpc()))

    def test_code_readiness_requires_an_https_execution_rpc(self):
        with patch.dict(os.environ, {
            "HELIUS_RPC_URL": "",
            "PUMPPORTAL_TRADE_LOCAL_URL": "https://trade.example.invalid",
        }, clear=True):
            self.assertFalse(live_execution_ready())




class PumpBuyCostGuardTests(unittest.TestCase):
    def _simulation(self, debit):
        from sniper_execution import TOKEN_2022_PROGRAM_ID
        return {
            "err": None,
            "preBalances": [10_000_000, 0, 1_000_000],
            "postBalances": [10_000_000 - debit, 767_350, 1_000_000],
            "preTokenBalances": [],
            "postTokenBalances": [{
                "accountIndex": 1, "owner": WALLET, "mint": MINT,
                "programId": TOKEN_2022_PROGRAM_ID,
                "uiTokenAmount": {"amount": "25240000", "decimals": 6},
            }],
        }

    def test_real_fill_cost_cohorts_exclude_only_recoverable_target_rent(self):
        from sniper_execution import _pump_buy_cost_cap_lamports, _pump_buy_simulated_cost
        cap = _pump_buy_cost_cap_lamports(0.002, 300)
        self.assertEqual(cap, 2_100_000)
        cheap = _pump_buy_simulated_cost(self._simulation(2_808_352), WALLET, MINT)
        costly = _pump_buy_simulated_cost(self._simulation(3_490_727), WALLET, MINT)
        self.assertEqual(cheap, 2_041_002)
        self.assertEqual(costly, 2_723_377)
        self.assertLessEqual(cheap, cap)
        self.assertGreater(costly, cap)

    def test_new_wallet_owned_secondary_token_account_rent_is_excluded(self):
        from sniper_execution import (
            TOKEN_2022_PROGRAM_ID, _pump_buy_cost_cap_lamports,
            _pump_buy_simulated_cost_components,
        )
        value = self._simulation(3_490_727)
        value["preBalances"][2] = 0
        value["postBalances"][2] = 700_000
        value["postTokenBalances"].append({
            "accountIndex": 2, "owner": WALLET, "mint": WRAPPED_SOL_MINT,
            "programId": TOKEN_2022_PROGRAM_ID,
            "uiTokenAmount": {"amount": "1", "decimals": 9},
        })
        cost, rent, gross_debit = _pump_buy_simulated_cost_components(value, WALLET, MINT)
        self.assertEqual(gross_debit, 3_490_727)
        self.assertEqual(rent, 1_467_350)
        self.assertEqual(cost, 2_023_377)
        self.assertLessEqual(cost, _pump_buy_cost_cap_lamports(0.002, 300))

    def test_existing_wallet_token_account_deposit_is_not_exempted_as_rent(self):
        from sniper_execution import (
            TOKEN_2022_PROGRAM_ID, _pump_buy_simulated_cost_components,
        )
        value = self._simulation(3_490_727)
        value["preBalances"][2] = 700_000
        value["postBalances"][2] = 1_400_000
        value["preTokenBalances"] = [{
            "accountIndex": 2, "owner": WALLET, "mint": WRAPPED_SOL_MINT,
            "programId": TOKEN_2022_PROGRAM_ID,
            "uiTokenAmount": {"amount": "0", "decimals": 9},
        }]
        value["postTokenBalances"].append({
            "accountIndex": 2, "owner": WALLET, "mint": WRAPPED_SOL_MINT,
            "programId": TOKEN_2022_PROGRAM_ID,
            "uiTokenAmount": {"amount": "1", "decimals": 9},
        })
        cost, rent, gross_debit = _pump_buy_simulated_cost_components(value, WALLET, MINT)
        self.assertEqual(gross_debit, 3_490_727)
        self.assertEqual(rent, 767_350)
        self.assertEqual(cost, 2_723_377)

    def test_new_pump_program_account_rent_is_verified_and_excluded(self):
        import base64
        from sniper_execution import (
            PUMP_PROGRAM_ID, _verified_new_pump_program_account_rent_lamports,
        )
        account = {
            "owner": str(PUMP_PROGRAM_ID),
            "lamports": 900_000,
            "data": [base64.b64encode(b"pump-volume-state").decode("ascii"), "base64"],
        }
        pre = [10_000_000, 0]
        post = [9_100_000, 900_000]
        self.assertEqual(
            _verified_new_pump_program_account_rent_lamports(
                pre, post, [None, account], ["wallet", "new-pda"], {17: 800_000},
            ),
            800_000,
        )
        # Existing accounts, wrong owners, and non-rent-exempt deposits are spend.
        self.assertEqual(
            _verified_new_pump_program_account_rent_lamports(
                [10_000_000, 1], post, [None, account], ["wallet", "new-pda"], {17: 800_000},
            ),
            0,
        )
        wrong_owner = dict(account, owner=WALLET)
        self.assertEqual(
            _verified_new_pump_program_account_rent_lamports(
                pre, post, [None, wrong_owner], ["wallet", "new-pda"], {17: 800_000},
            ),
            0,
        )
        self.assertEqual(
            _verified_new_pump_program_account_rent_lamports(
                pre, post, [None, dict(account, lamports=799_999)], ["wallet", "new-pda"], {17: 800_000},
            ),
            0,
        )

    def test_verified_pump_program_rent_is_excluded_from_buy_cost(self):
        from sniper_execution import (
            _pump_buy_cost_cap_lamports, _pump_buy_simulated_cost_components,
        )
        value = self._simulation(3_490_727)
        cost, rent, gross_debit = _pump_buy_simulated_cost_components(
            value, WALLET, MINT, verified_program_rent_lamports=723_377,
        )
        self.assertEqual(gross_debit, 3_490_727)
        self.assertEqual(rent, 1_490_727)
        self.assertEqual(cost, 2_000_000)
        self.assertLessEqual(cost, _pump_buy_cost_cap_lamports(0.002, 300))

    def test_unrelated_account_rent_is_not_deducted(self):
        from sniper_execution import _pump_buy_simulated_cost
        value = self._simulation(3_490_727)
        value["postBalances"][2] = 1_600_000
        self.assertEqual(_pump_buy_simulated_cost(value, WALLET, MINT), 2_723_377)

    def test_no_delivery_rejected(self):
        from sniper_execution import LiveExecutionError, _pump_buy_simulated_cost
        value = self._simulation(2_808_352)
        value["postTokenBalances"][0]["owner"] = MINT
        with self.assertRaisesRegex(LiveExecutionError, "token_delivery_missing"):
            _pump_buy_simulated_cost(value, WALLET, MINT)

    def test_legacy_rpc_is_distinct_from_verified_cost(self):
        from sniper_execution import LiveExecutionError, _pump_buy_simulated_cost
        with self.assertRaisesRegex(LiveExecutionError, "balances_unavailable"):
            _pump_buy_simulated_cost({"err": None}, WALLET, MINT)




class BuyCostCapTests(unittest.IsolatedAsyncioTestCase):
    def _simulation(self, wallet, mint, *, debit, rent=0):
        return {
            "err": None,
            "preBalances": [1_000_000_000, 0, 0],
            "postBalances": [1_000_000_000 - debit, rent, 0],
            "preTokenBalances": [],
            "postTokenBalances": [{
                "accountIndex": 1,
                "mint": mint,
                "owner": wallet,
                "programId": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
                "uiTokenAmount": {"amount": "100", "decimals": 0, "uiAmount": 100},
            }],
        }

    def test_cost_components_use_full_wallet_debit_including_rent(self):
        value = self._simulation(WALLET, MINT, debit=3_000_000, rent=2_000_000)
        net, verified_rent, gross = _pump_buy_simulated_cost_components(value, WALLET, MINT)
        self.assertEqual(net, 1_000_000)
        self.assertEqual(verified_rent, 2_000_000)
        self.assertEqual(gross, 3_000_000)

    def test_cost_components_fail_closed_when_token_delivery_is_missing(self):
        value = {
            "preBalances": [1_000_000_000],
            "postBalances": [999_000_000],
            "preTokenBalances": [],
            "postTokenBalances": [],
        }
        with self.assertRaisesRegex(LiveExecutionError, "token_delivery_missing"):
            _pump_buy_simulated_cost_components(value, WALLET, MINT)

    async def test_jupiter_guard_accepts_complete_simulation_under_gross_cap(self):
        wallet = Keypair()
        public_key = str(wallet.pubkey())
        token_account = Pubkey.new_unique()
        program_id = Pubkey.new_unique()
        instruction = Instruction(
            program_id, b"simulation-fixture",
            [AccountMeta(token_account, is_signer=False, is_writable=True)],
        )
        message = MessageV0.try_compile(wallet.pubkey(), [instruction], [], Hash.default())
        signed = bytes(VersionedTransaction(message, [wallet]))
        self.assertEqual(str(message.account_keys[1]), str(token_account))
        simulation = self._simulation(public_key, MINT, debit=1_900_000)
        with patch("sniper_execution._solana_rpc_call", new=AsyncMock(return_value={"value": simulation})) as rpc:
            await _guard_jupiter_buy_cost(
                signed, public_key=public_key, mint=MINT, amount=0.002,
                max_slippage_bps=100,
            )
        rpc.assert_awaited_once()
        self.assertEqual(rpc.await_args.args[0], "simulateTransaction")

    async def test_jupiter_guard_allows_verified_rent_on_top_of_trade_cap(self):
        wallet = Keypair()
        public_key = str(wallet.pubkey())
        token_account = Pubkey.new_unique()
        program_id = Pubkey.new_unique()
        instruction = Instruction(
            program_id, b"simulation-fixture",
            [AccountMeta(token_account, is_signer=False, is_writable=True)],
        )
        message = MessageV0.try_compile(wallet.pubkey(), [instruction], [], Hash.default())
        signed = bytes(VersionedTransaction(message, [wallet]))
        self.assertEqual(str(message.account_keys[1]), str(token_account))
        # Gross debit exceeds the trade cap, but verified new token-account
        # rent is allowed on top; swap spend remains below the cap.
        simulation = self._simulation(public_key, MINT, debit=3_000_000, rent=2_500_000)
        with patch("sniper_execution._solana_rpc_call", new=AsyncMock(return_value={"value": simulation})):
            result = await _guard_jupiter_buy_cost(
                signed, public_key=public_key, mint=MINT, amount=0.002,
                max_slippage_bps=100,
            )
        self.assertTrue(result["withinCap"])
        self.assertEqual(result["grossDebitLamports"], 3_000_000)
        self.assertEqual(result["tokenAccountRentLamports"], 2_500_000)

    async def test_jupiter_guard_fails_closed_when_simulation_unavailable(self):
        wallet = Keypair()
        public_key = str(wallet.pubkey())
        token_account = Pubkey.new_unique()
        program_id = Pubkey.new_unique()
        instruction = Instruction(
            program_id, b"simulation-fixture",
            [AccountMeta(token_account, is_signer=False, is_writable=True)],
        )
        message = MessageV0.try_compile(wallet.pubkey(), [instruction], [], Hash.default())
        signed = bytes(VersionedTransaction(message, [wallet]))
        self.assertEqual(str(message.account_keys[1]), str(token_account))
        with patch("sniper_execution._solana_rpc_call", new=AsyncMock(side_effect=TimeoutError())):
            with self.assertRaisesRegex(LiveExecutionError, "jupiter_buy_cost_check_unavailable"):
                await _guard_jupiter_buy_cost(
                    signed, public_key=public_key, mint=MINT, amount=0.002,
                    max_slippage_bps=100,
                )


    async def test_pump_guard_allows_verified_rent_on_top_of_trade_cap_before_relay(self):
        wallet = Keypair()
        public_key = str(wallet.pubkey())
        token_account = Pubkey.new_unique()
        program_id = Pubkey.new_unique()
        instruction = Instruction(
            program_id, b"simulation-fixture",
            [AccountMeta(token_account, is_signer=False, is_writable=True)],
        )
        message = MessageV0.try_compile(wallet.pubkey(), [instruction], [], Hash.default())
        signed = bytes(VersionedTransaction(message, [wallet]))
        self.assertEqual(str(message.account_keys[1]), str(token_account))
        value = self._simulation(public_key, MINT, debit=3_000_000, rent=2_500_000)
        session = MagicMock()
        response = MagicMock(status=200)
        response.json = AsyncMock(return_value={"result": {"value": value}})
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        session.post.return_value = context
        with patch("sniper_execution._pump_new_program_account_rent", new=AsyncMock(return_value=0)):
            await _guard_pump_buy_cost(
                session, "https://rpc.invalid", signed,
                public_key=public_key, mint=MINT, amount=0.002,
                max_slippage_bps=100,
            )
        session.post.assert_called_once()

    async def test_pump_guard_classifies_6002_as_requotable_simulation_failure(self):
        wallet = Keypair()
        public_key = str(wallet.pubkey())
        token_account = Pubkey.new_unique()
        program_id = Pubkey.new_unique()
        instruction = Instruction(
            program_id, b"simulation-fixture",
            [AccountMeta(token_account, is_signer=False, is_writable=True)],
        )
        message = MessageV0.try_compile(wallet.pubkey(), [instruction], [], Hash.default())
        signed = bytes(VersionedTransaction(message, [wallet]))
        session = MagicMock()
        response = MagicMock(status=200)
        response.json = AsyncMock(return_value={"result": {"value": {
            "err": {"InstructionError": [3, {"Custom": 6002}]},
            "logs": ["Program log: Error Number: 6002", "Program log: TooMuchSolRequired"],
            "unitsConsumed": 107460,
        }}})
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        session.post.return_value = context
        with self.assertRaisesRegex(LiveExecutionError, "pump_buy_cost_simulation_rejected_6002"):
            await _guard_pump_buy_cost(
                session, "https://rpc.invalid", signed,
                public_key=public_key, mint=MINT, amount=0.002,
                max_slippage_bps=300,
            )
        session.post.assert_called_once()

    async def test_pump_guard_fails_closed_when_simulation_response_is_incomplete(self):
        wallet = Keypair()
        public_key = str(wallet.pubkey())
        token_account = Pubkey.new_unique()
        program_id = Pubkey.new_unique()
        instruction = Instruction(
            program_id, b"simulation-fixture",
            [AccountMeta(token_account, is_signer=False, is_writable=True)],
        )
        message = MessageV0.try_compile(wallet.pubkey(), [instruction], [], Hash.default())
        signed = bytes(VersionedTransaction(message, [wallet]))
        self.assertEqual(str(message.account_keys[1]), str(token_account))
        session = MagicMock()
        response = MagicMock(status=200)
        response.json = AsyncMock(return_value={"result": {"value": {"err": None}}})
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        session.post.return_value = context
        with self.assertRaisesRegex(LiveExecutionError, "pump_buy_cost_check_unavailable"):
            await _guard_pump_buy_cost(
                session, "https://rpc.invalid", signed,
                public_key=public_key, mint=MINT, amount=0.002,
                max_slippage_bps=100,
            )



class JupiterCostDiagnosticTests(unittest.IsolatedAsyncioTestCase):
    async def test_diagnostic_signs_and_simulates_without_broadcast_or_order_creation(self):
        wallet = Keypair()
        public_key = str(wallet.pubkey())
        secret = base58.b58encode(bytes(wallet)).decode()
        order = {
            "inputMint": WRAPPED_SOL_MINT, "outputMint": MINT,
            "inAmount": "2000000", "outAmount": "100000",
            "otherAmountThreshold": "95000", "taker": public_key,
            "transaction": "unsigned", "requestId": "diagnostic-only", "router": "test-router",
        }
        cost = {"netCostLamports": 1_900_000, "tokenAccountRentLamports": 0,
                "grossDebitLamports": 1_900_000, "capLamports": 2_100_000, "withinCap": True}
        with patch("sniper_execution._jupiter_get_order", new=AsyncMock(return_value=order)) as get_order, \
             patch("sniper_execution._validate_dex_exact_in_quote", return_value=("95000", "95000")), \
             patch("sniper_execution._simulate_jupiter_order", new=AsyncMock(return_value={"ok": True})), \
             patch("sniper_execution._check_dex_reverse_quote", new=AsyncMock()) as reverse_quote, \
             patch("sniper_execution._sign_jupiter_transaction", return_value=b"signed-but-not-broadcast"), \
             patch("sniper_execution._guard_jupiter_buy_cost", new=AsyncMock(return_value=cost)) as guard, \
             patch("sniper_execution.ClientSession") as http_session:
            result = await diagnose_jupiter_buy_cost(
                public_key=public_key, secret_key_base58=secret, mint=MINT,
                amount=0.002, max_slippage_bps=500,
            )
        self.assertTrue(result["ok"])
        self.assertFalse(result["broadcast"])
        self.assertFalse(result["orderCreated"])
        self.assertEqual(result["cost"], cost)
        get_order.assert_awaited_once()
        reverse_quote.assert_awaited_once()
        guard.assert_awaited_once()
        http_session.assert_not_called()


class JupiterPumpQuoteRouteTests(unittest.TestCase):
    def _order_and_simulation(self, include_usdc=True, discriminator=None):
        payer = Keypair()
        base_mint = Pubkey.from_string(MINT)
        quote_mint = Pubkey.from_string(
            USDC_MINT if include_usdc else "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
        )
        pump_program = Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
        keys = [payer.pubkey(), Pubkey.new_unique(), base_mint, quote_mint, pump_program]
        keys.extend(Pubkey.new_unique() for _ in range(13))
        instruction = CompiledInstruction(1, bytes([1]), bytes([2, 3]))
        message = MessageV0(
            MessageHeader(1, 0, 17), keys, Hash.default(), [instruction], [],
        )
        transaction = VersionedTransaction.populate(message, [Signature.default()])
        encoded = base64.b64encode(bytes(transaction)).decode("ascii")
        disc = discriminator or bytes([7, 5, 29, 196, 245, 23, 101, 80])
        inner_data = base58.b58encode(disc + bytes(16)).decode("ascii")
        simulation = {
            "ok": True,
            "innerInstructions": [{
                "index": 0,
                "instructions": [{
                    "programIdIndex": 4,
                    "accounts": list(range(1, 18)),
                    "data": inner_data,
                }],
            }],
        }
        return {"transaction": encoded}, simulation, keys

    def test_jupiter_route_requires_simulated_pump_v3_buy_with_usdc_quote(self):
        async def run():
            order, simulation, keys = self._order_and_simulation(include_usdc=True)
            with patch("sniper_execution._resolve_message_v0_account_keys",
                       new=AsyncMock(return_value=keys)):
                await _validate_jupiter_pump_v3_quote_simulation(
                    order, simulation, mint=MINT, quote_mint=USDC_MINT,
                )
        asyncio.run(run())

    def test_jupiter_route_without_usdc_quote_is_rejected(self):
        async def run():
            order, simulation, keys = self._order_and_simulation(include_usdc=False)
            with patch("sniper_execution._resolve_message_v0_account_keys",
                       new=AsyncMock(return_value=keys)):
                with self.assertRaisesRegex(LiveExecutionError, "jupiter_pump_v3_usdc_route_missing"):
                    await _validate_jupiter_pump_v3_quote_simulation(
                        order, simulation, mint=MINT, quote_mint=USDC_MINT,
                    )
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()


class JupiterOrderQueryParameterTests(unittest.TestCase):
    def test_numeric_query_fields_use_documented_integer_types(self):
        params = _jupiter_order_query_params(
            input_mint=MINT, output_mint=WRAPPED_SOL_MINT,
            amount_raw="36028572000", taker=WALLET,
            slippage_bps=300, fee_lamports=1000,
        )
        self.assertIs(type(params["slippageBps"]), int)
        self.assertIs(type(params["priorityFeeLamports"]), int)
        self.assertEqual(params["broadcastFeeType"], "maxCap")
        self.assertEqual(params["amount"], "36028572000")

    def test_zero_priority_fee_omits_optional_fee_parameters(self):
        params = _jupiter_order_query_params(
            input_mint=MINT, output_mint=WRAPPED_SOL_MINT,
            amount_raw="1", taker=WALLET,
            slippage_bps=300, fee_lamports=0,
        )
        self.assertNotIn("priorityFeeLamports", params)
        self.assertNotIn("broadcastFeeType", params)


class JupiterSafeErrorDiagnosticTests(unittest.TestCase):
    def test_machine_error_code_is_preserved_safely(self):
        self.assertEqual(
            _jupiter_safe_error_suffix({"code": "TOKEN_NOT_TRADABLE"}, "ignored"),
            "_token_not_tradable",
        )

    def test_human_error_maps_to_allowlisted_category(self):
        self.assertEqual(
            _jupiter_safe_error_suffix({}, "Token is not tradable for this route"),
            "_token_not_tradable",
        )

    def test_unknown_error_does_not_leak_provider_text(self):
        self.assertEqual(
            _jupiter_safe_error_suffix({}, "wallet=secret-token-123 request-id=abc"),
            "_provider_rejected",
        )


class WalletTokenBalanceExactAmountTests(unittest.IsolatedAsyncioTestCase):
    async def test_uses_raw_amount_when_ui_amount_string_missing(self):
        import sniper_execution as execution
        rpc_result = {"value": [{
            "account": {"data": {"parsed": {"info": {
                "owner": WALLET, "mint": MINT,
                "tokenAmount": {"amount": "123456789012345678", "decimals": 6, "uiAmountString": None},
            }}}}
        }]}
        with patch.object(execution, "_solana_rpc_call", new=AsyncMock(return_value=rpc_result)):
            result = await execution.get_wallet_token_balance(WALLET, MINT)
        self.assertEqual(result["rawAmount"], "123456789012345678")
        self.assertEqual(result["amount"], "123456789012.345678")
        self.assertEqual(result["decimals"], 6)

    async def test_aggregates_multiple_token_accounts_in_raw_units(self):
        import sniper_execution as execution
        def account(raw):
            return {"account": {"data": {"parsed": {"info": {
                "owner": WALLET, "mint": MINT,
                "tokenAmount": {"amount": raw, "decimals": 3},
            }}}}}
        with patch.object(execution, "_solana_rpc_call", new=AsyncMock(return_value={"value": [account("1001"), account("2002")]})):
            result = await execution.get_wallet_token_balance(WALLET, MINT)
        self.assertEqual(result["rawAmount"], "3003")
        self.assertEqual(result["amount"], "3.003")

    async def test_rejects_malformed_raw_amount_instead_of_assuming_zero(self):
        import sniper_execution as execution
        rpc_result = {"value": [{
            "account": {"data": {"parsed": {"info": {
                "owner": WALLET, "mint": MINT,
                "tokenAmount": {"amount": "1.5", "decimals": 6},
            }}}}
        }]}
        with patch.object(execution, "_solana_rpc_call", new=AsyncMock(return_value=rpc_result)):
            with self.assertRaisesRegex(execution.LiveExecutionError, "solana_token_balance_parse_failed"):
                await execution.get_wallet_token_balance(WALLET, MINT)

    async def test_rejects_mismatched_owner_or_mint_in_filtered_rpc_result(self):
        import sniper_execution as execution
        rpc_result = {"value": [{
            "account": {"data": {"parsed": {"info": {
                "owner": "22222222222222222222222222222222", "mint": MINT,
                "tokenAmount": {"amount": "100", "decimals": 6},
            }}}}
        }]}
        with patch.object(execution, "_solana_rpc_call", new=AsyncMock(return_value=rpc_result)):
            with self.assertRaisesRegex(execution.LiveExecutionError, "solana_token_balance_parse_failed"):
                await execution.get_wallet_token_balance(WALLET, MINT)

    async def test_rejects_non_integer_or_boolean_decimals(self):
        import sniper_execution as execution
        for decimals in ("6", 6.0, True, -1, 19):
            rpc_result = {"value": [{
                "account": {"data": {"parsed": {"info": {
                    "owner": WALLET, "mint": MINT,
                    "tokenAmount": {"amount": "100", "decimals": decimals},
                }}}}
            }]}
            with self.subTest(decimals=decimals):
                with patch.object(execution, "_solana_rpc_call", new=AsyncMock(return_value=rpc_result)):
                    with self.assertRaisesRegex(execution.LiveExecutionError, "solana_token_balance_parse_failed"):
                        await execution.get_wallet_token_balance(WALLET, MINT)


class SolanaRpcFailoverDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_on_first_provider_is_logged_and_falls_through(self):
        import sniper_execution as execution
        providers = [
            ("https://publicnode.invalid", {}, "publicnode"),
            ("https://quicknode.invalid", {"x-token": "secret-test-token"}, "quicknode"),
        ]
        response = AsyncMock(side_effect=[
            TimeoutError("do not log endpoint or secret"),
            (200, {"jsonrpc": "2.0", "result": 12345}, None),
        ])
        with patch.dict(execution._PROVIDER_COOLDOWN_UNTIL, {}, clear=True), \
             patch.dict(execution._PROVIDER_TRANSPORT_COOLDOWN_UNTIL, {}, clear=True), \
             patch("sniper_execution._rpc_providers", return_value=providers), \
             patch("sniper_execution._rpc_response_once", response), \
             patch("sniper_execution.ClientSession") as factory, \
             self.assertLogs("zombcash.sniper.execution", level="INFO") as captured:
            context = factory.return_value
            context.__aenter__ = AsyncMock(return_value=MagicMock())
            context.__aexit__ = AsyncMock(return_value=False)
            result = await execution._solana_rpc_call("getBlockHeight", [])
        self.assertEqual(result, 12345)
        self.assertEqual(response.await_count, 2)
        logs = "\n".join(captured.output)
        self.assertIn("provider=publicnode", logs)
        self.assertIn("reason=timeout", logs)
        self.assertIn("provider=quicknode", logs)
        self.assertIn("outcome=success", logs)
        self.assertNotIn("secret-test-token", logs)
        self.assertNotIn("https://", logs)

    async def test_json_rpc_error_logs_code_without_provider_message(self):
        import sniper_execution as execution
        providers = [("https://publicnode.invalid", {}, "publicnode")]
        response = AsyncMock(return_value=(
            200, {"jsonrpc": "2.0", "error": {"code": -32005, "message": "quota secret endpoint"}}, None
        ))
        with patch("sniper_execution._rpc_providers", return_value=providers), \
             patch("sniper_execution._rpc_response_once", response), \
             patch("sniper_execution.ClientSession") as factory, \
             self.assertLogs("zombcash.sniper.execution", level="WARNING") as captured:
            context = factory.return_value
            context.__aenter__ = AsyncMock(return_value=MagicMock())
            context.__aexit__ = AsyncMock(return_value=False)
            with self.assertRaisesRegex(execution.LiveExecutionError, "solana_rpc_request_inconclusive"):
                await execution._solana_rpc_call("getMultipleAccounts", [["address"]])
        logs = "\n".join(captured.output)
        self.assertIn("reason=json_rpc_error", logs)
        self.assertIn("rpc_code=-32005", logs)
        self.assertNotIn("quota secret endpoint", logs)


    async def test_single_empty_signature_history_is_not_proof_of_absence(self):
        import sniper_execution as execution
        providers = [
            ("https://quicknode.invalid", {}, "quicknode"),
            ("https://public.invalid", {}, "solana_public"),
        ]
        response = AsyncMock(side_effect=[
            (200, {"jsonrpc": "2.0", "result": {"value": [None]}}, None),
            TimeoutError("provider unavailable"),
        ])
        with (
            patch("sniper_execution._rpc_providers", return_value=providers),
            patch("sniper_execution._rpc_response_once", response),
            patch("sniper_execution.ClientSession") as factory,
            self.assertLogs("zombcash.sniper.execution", level="WARNING") as captured,
        ):
            context = factory.return_value
            context.__aenter__ = AsyncMock(return_value=MagicMock())
            context.__aexit__ = AsyncMock(return_value=False)
            with self.assertRaisesRegex(execution.LiveExecutionError, "absence_quorum_not_met"):
                await execution._solana_rpc_call("getSignatureStatuses", [["sig"], {"searchTransactionHistory": True}])
        self.assertIn("empty_responses=1", "\n".join(captured.output))

    async def test_two_independent_empty_signature_histories_meet_absence_quorum(self):
        import sniper_execution as execution
        providers = [
            ("https://quicknode.invalid", {}, "quicknode"),
            ("https://public.invalid", {}, "solana_public"),
        ]
        empty = {"jsonrpc": "2.0", "result": {"value": [None]}}
        response = AsyncMock(side_effect=[(200, empty, None), (200, empty, None)])
        cooldowns = execution._PROVIDER_TRANSPORT_COOLDOWN_UNTIL
        previous = dict(cooldowns)
        try:
            cooldowns.clear()
            with (
                patch("sniper_execution._rpc_providers", return_value=providers),
                patch("sniper_execution._rpc_response_once", response),
                patch("sniper_execution.ClientSession") as factory,
            ):
                context = factory.return_value
                context.__aenter__ = AsyncMock(return_value=MagicMock())
                context.__aexit__ = AsyncMock(return_value=False)
                result = await execution._solana_rpc_call("getSignatureStatuses", [["sig"], {"searchTransactionHistory": True}])
            self.assertEqual(result, empty["result"])
        finally:
            cooldowns.clear()
            cooldowns.update(previous)

    async def test_single_null_transaction_lookup_is_not_proof_of_absence(self):
        import sniper_execution as execution
        providers = [
            ("https://quicknode.invalid", {}, "quicknode"),
            ("https://public.invalid", {}, "solana_public"),
        ]
        response = AsyncMock(side_effect=[
            (200, {"jsonrpc": "2.0", "result": None}, None),
            TimeoutError("provider unavailable"),
        ])
        with (
            patch("sniper_execution._rpc_providers", return_value=providers),
            patch("sniper_execution._rpc_response_once", response),
            patch("sniper_execution.ClientSession") as factory,
        ):
            context = factory.return_value
            context.__aenter__ = AsyncMock(return_value=MagicMock())
            context.__aexit__ = AsyncMock(return_value=False)
            with self.assertRaisesRegex(execution.LiveExecutionError, "absence_quorum_not_met"):
                await execution._solana_rpc_call("getTransaction", ["sig", {"commitment": "confirmed"}])


class PreLaunchPumpPortal400RetryTests(unittest.TestCase):
    def test_local_api_never_receives_lightning_api_key(self):
        import os
        from urllib.parse import parse_qs, urlsplit
        from unittest.mock import patch
        from sniper_execution import _pumpportal_trade_local_url
        with patch.dict(os.environ, {
            "PUMPPORTAL_TRADE_LOCAL_URL": "https://pumpportal.fun/api/trade-local",
            "PUMPPORTAL_API_KEY": "test-key-value",
        }, clear=True):
            url, configured = _pumpportal_trade_local_url()
            self.assertFalse(configured)
            self.assertNotIn("api-key", parse_qs(urlsplit(url).query))
        with patch.dict(os.environ, {
            "PUMPPORTAL_TRADE_LOCAL_URL": "https://pumpportal.fun/api/trade-local?api-key=existing",
            "PUMPPORTAL_API_KEY": "second-key",
        }, clear=True):
            url, configured = _pumpportal_trade_local_url()
            self.assertFalse(configured)
            self.assertNotIn("api-key", parse_qs(urlsplit(url).query))
        with patch.dict(os.environ, {
            "PUMPPORTAL_TRADE_LOCAL_URL": "https://proxy.example/api/trade-local?api-key=proxy",
            "PUMPPORTAL_API_KEY": "must-not-leak",
        }, clear=True):
            url, configured = _pumpportal_trade_local_url()
            self.assertTrue(configured)
            self.assertEqual(parse_qs(urlsplit(url).query).get("api-key"), ["proxy"])


    def test_local_api_keyless_retry_strips_only_official_pumpportal_query_key(self):
        from sniper_execution import _pumpportal_local_url_without_api_key

        self.assertEqual(
            _pumpportal_local_url_without_api_key(
                "https://pumpportal.fun/api/trade-local?api-key=secret&keep=1"
            ),
            "https://pumpportal.fun/api/trade-local?keep=1",
        )
        self.assertEqual(
            _pumpportal_local_url_without_api_key(
                "https://proxy.example/api/trade-local?api-key=proxy-token"
            ),
            "https://proxy.example/api/trade-local?api-key=proxy-token",
        )

    def test_only_prelaunch_buy_retries_http400_before_signing(self):
        from pathlib import Path
        runtime_dir = Path(__file__).parents[1]
        execution = (runtime_dir / "sniper_execution.py").read_text(encoding="utf-8")
        lifecycle = (runtime_dir / "sniper_live_lifecycle.py").read_text(encoding="utf-8")
        worker = execution[execution.index("async def execute_pumpportal_local_trade"):]
        self.assertIn("pre_launch_entry: bool = False", worker)
        self.assertIn(
            'if pre_launch_entry and side == "buy" and error_code == "pumpportal_http_400":',
            worker,
        )
        self.assertIn("enumerate((0.25, 0.5), start=1)", worker)
        self.assertIn("await asyncio.sleep(delay_seconds)", worker)
        self.assertIn("retrying unsigned build", worker)
        self.assertIn('retry_code != "pumpportal_http_400"', worker)
        self.assertIn('"buy_prebroadcast_" + retry_code + "_retry_exhausted"', worker)
        self.assertIn('"pre_launch_entry": pre_launch_pumpportal_buy', lifecycle)
        self.assertIn('source_attribution.get("strategy") == "pre_launch_entry"', lifecycle)
        self.assertIn("selected_executor is execute_pumpportal_local_trade", lifecycle)
        self.assertLess(worker.index("retrying unsigned build"), worker.index("prepare_signed_ms"))


class BuyRelaySafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.wallet = Keypair()
        self.message = MessageV0.try_compile(self.wallet.pubkey(), [], [], Hash.default())
        self.tx = VersionedTransaction(self.message, [self.wallet])
        self.kwargs = dict(public_key=str(self.wallet.pubkey()), secret_key_base58=base58.b58encode(bytes(self.wallet)).decode(), mint=MINT, side="buy", amount=0.002, max_slippage_bps=100, pool="pump")

    async def test_pump_cost_guard_strips_every_signature_before_rpc(self):
        from sniper_execution import _guard_pump_buy_cost
        transport = AsyncMock(return_value={"result": {"value": {"err": {"InstructionError": [0, {"Custom": 6002}]}, "logs": ["Error Number: 6002"]}}})
        with patch("sniper_execution._simulate_signed_rpc", transport):
            with self.assertRaisesRegex(LiveExecutionError, "6002"):
                await _guard_pump_buy_cost(None, "https://rpc.invalid", bytes(self.tx), public_key=str(self.wallet.pubkey()), mint=MINT, amount=0.002, max_slippage_bps=100)
        payload = transport.await_args.args[1]
        simulation = VersionedTransaction.from_bytes(base64.b64decode(payload["params"][0]))
        self.assertEqual(simulation.message, self.tx.message)
        self.assertTrue(all(sig == Signature.default() for sig in simulation.signatures))
        self.assertFalse(payload["params"][1]["sigVerify"])

    async def test_jupiter_cost_guard_strips_every_signature_before_rpc(self):
        mock = AsyncMock(return_value={"value": {"err": "test rejection"}})
        with patch("sniper_execution._solana_rpc_call", mock):
            with self.assertRaisesRegex(LiveExecutionError, "jupiter_buy_cost_check_unavailable"):
                await _guard_jupiter_buy_cost(bytes(self.tx), public_key=str(self.wallet.pubkey()), mint=MINT, amount=0.002, max_slippage_bps=100)
        params = mock.await_args.args[1]
        simulation = VersionedTransaction.from_bytes(base64.b64decode(params[0]))
        self.assertEqual(simulation.message, self.tx.message)
        self.assertTrue(all(sig == Signature.default() for sig in simulation.signatures))
        self.assertFalse(params[1]["sigVerify"])

    async def test_prelaunch_http400_rebuilds_once_before_any_signature_or_broadcast(self):
        from sniper_execution import execute_pumpportal_local_trade
        events = []
        signature = str(self.tx.signatures[0])

        async def reserve(sig, height, route):
            events.append(("reserve", sig, route))

        async def relay(session, payload, sig):
            events.append(("relay", sig))
            return 200, {"result": sig}, "test"

        build = AsyncMock(side_effect=[
            LiveExecutionError("pumpportal_http_400"),
            bytes(self.tx),
        ])
        with (
            patch.dict(os.environ, {"SNIPER_LIVE_TRADING_ENABLED": "true", "HELIUS_RPC_URL": "https://rpc.invalid"}),
            patch("sniper_execution._build_signed_pumpportal_transaction", new=build),
            patch("sniper_execution._guard_pump_buy_cost", new=AsyncMock()),
            patch("sniper_execution._send_signed_rpc", side_effect=relay),
            patch("sniper_execution.fetch_signature_status", new=AsyncMock(return_value={"confirmationStatus": "confirmed", "slot": 123, "err": None})),
            patch("sniper_execution.asyncio.sleep", new=AsyncMock()) as sleep,
        ):
            result = await execute_pumpportal_local_trade(
                **self.kwargs, before_broadcast=reserve, pre_launch_entry=True,
            )

        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(build.await_count, 2)
        sleep.assert_awaited_once_with(0.25)
        self.assertEqual(events, [("reserve", signature, "pumpportal"), ("relay", signature)])

    async def test_prelaunch_http400_second_delayed_retry_recovers_before_signing(self):
        from sniper_execution import execute_pumpportal_local_trade
        events = []
        signature = str(self.tx.signatures[0])

        async def reserve(sig, height, route):
            events.append(("reserve", sig, route))

        async def relay(session, payload, sig):
            events.append(("relay", sig))
            return 200, {"result": sig}, "test"

        build = AsyncMock(side_effect=[
            LiveExecutionError("pumpportal_http_400"),
            LiveExecutionError("pumpportal_http_400"),
            bytes(self.tx),
        ])
        with (
            patch.dict(os.environ, {"SNIPER_LIVE_TRADING_ENABLED": "true", "HELIUS_RPC_URL": "https://rpc.invalid"}),
            patch("sniper_execution._build_signed_pumpportal_transaction", new=build),
            patch("sniper_execution._guard_pump_buy_cost", new=AsyncMock()),
            patch("sniper_execution._send_signed_rpc", side_effect=relay),
            patch("sniper_execution.fetch_signature_status", new=AsyncMock(return_value={"confirmationStatus": "confirmed", "slot": 123, "err": None})),
            patch("sniper_execution.asyncio.sleep", new=AsyncMock()) as sleep,
        ):
            result = await execute_pumpportal_local_trade(
                **self.kwargs, before_broadcast=reserve, pre_launch_entry=True,
            )

        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(build.await_count, 3)
        self.assertEqual(
            [call.args[0] for call in sleep.await_args_list],
            [0.25, 0.5],
        )
        self.assertEqual(events, [("reserve", signature, "pumpportal"), ("relay", signature)])

    async def test_prelaunch_http400_tries_pumpswap_then_auto_after_pump_retries(self):
        from sniper_execution import execute_pumpportal_local_trade
        events = []
        signature = str(self.tx.signatures[0])

        async def reserve(sig, height, route):
            events.append(("reserve", sig, route))

        async def relay(session, payload, sig):
            events.append(("relay", sig))
            return 200, {"result": sig}, "test"

        build = AsyncMock(side_effect=[
            LiveExecutionError("pumpportal_http_400"),
            LiveExecutionError("pumpportal_http_400"),
            LiveExecutionError("pumpportal_http_400"),
            LiveExecutionError("pumpportal_http_400"),
            bytes(self.tx),
        ])
        with (
            patch.dict(os.environ, {"SNIPER_LIVE_TRADING_ENABLED": "true", "HELIUS_RPC_URL": "https://rpc.invalid"}),
            patch("sniper_execution._build_signed_pumpportal_transaction", new=build),
            patch("sniper_execution._guard_pump_buy_cost", new=AsyncMock()),
            patch("sniper_execution._send_signed_rpc", side_effect=relay),
            patch("sniper_execution.fetch_signature_status", new=AsyncMock(return_value={"confirmationStatus": "confirmed", "slot": 123, "err": None})),
            patch("sniper_execution.asyncio.sleep", new=AsyncMock()),
        ):
            result = await execute_pumpportal_local_trade(
                **self.kwargs, before_broadcast=reserve, pre_launch_entry=True,
            )

        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(build.await_count, 5)
        self.assertEqual(build.await_args_list[3].args[1]["pool"], "pump-amm")
        self.assertEqual(build.await_args_list[4].args[1]["pool"], "auto")
        self.assertEqual(events, [("reserve", signature, "pumpportal"), ("relay", signature)])


    async def test_prelaunch_http400_retry_exhaustion_never_signs_or_broadcasts(self):
        from sniper_execution import execute_pumpportal_local_trade
        build = AsyncMock(side_effect=[
            LiveExecutionError("pumpportal_http_400"),
            LiveExecutionError("pumpportal_http_400"),
            LiveExecutionError("pumpportal_http_400"),
            LiveExecutionError("pumpportal_http_400"),
            LiveExecutionError("pumpportal_http_400"),
        ])
        reserve = AsyncMock()
        relay = AsyncMock()
        with (
            patch.dict(os.environ, {"SNIPER_LIVE_TRADING_ENABLED": "true", "HELIUS_RPC_URL": "https://rpc.invalid"}),
            patch("sniper_execution._build_signed_pumpportal_transaction", new=build),
            patch("sniper_execution._guard_pump_buy_cost", new=AsyncMock()),
            patch("sniper_execution._send_signed_rpc", new=relay),
            patch("sniper_execution.asyncio.sleep", new=AsyncMock()),
        ):
            with self.assertRaisesRegex(
                LiveExecutionError,
                "buy_prebroadcast_pumpportal_http_400_retry_exhausted",
            ):
                await execute_pumpportal_local_trade(
                    **self.kwargs, before_broadcast=reserve, pre_launch_entry=True,
                )
        self.assertEqual(build.await_count, 5)
        reserve.assert_not_awaited()
        relay.assert_not_awaited()


    async def test_non_prelaunch_http400_does_not_retry_builder(self):
        from sniper_execution import execute_pumpportal_local_trade
        build = AsyncMock(side_effect=LiveExecutionError("pumpportal_http_400"))
        with (
            patch.dict(os.environ, {"SNIPER_LIVE_TRADING_ENABLED": "true", "HELIUS_RPC_URL": "https://rpc.invalid"}),
            patch("sniper_execution._build_signed_pumpportal_transaction", new=build),
            patch("sniper_execution._guard_pump_buy_cost", new=AsyncMock()),
            patch("sniper_execution._send_signed_rpc", new=AsyncMock()) as relay,
        ):
            with self.assertRaisesRegex(LiveExecutionError, "buy_prebroadcast_pumpportal_http_400"):
                await execute_pumpportal_local_trade(**self.kwargs, pre_launch_entry=False)
        self.assertEqual(build.await_count, 1)
        relay.assert_not_awaited()


    async def test_relay_rejection_never_rebuilds_buy_and_preserves_reserved_signature(self):
        from sniper_execution import execute_pumpportal_local_trade
        events = []
        async def reserve(signature, height, route):
            events.append(("reserve", signature))
        async def relay(session, payload, signature):
            events.append(("relay", signature))
            return 200, {"error": {"code": -32002, "data": {"logs": ["Error Number: 6002"]}}}, "test"
        with patch.dict(os.environ, {"SNIPER_LIVE_TRADING_ENABLED": "true", "HELIUS_RPC_URL": "https://rpc.invalid"}), patch("sniper_execution._build_signed_pumpportal_transaction", new=AsyncMock(return_value=bytes(self.tx))) as build, patch("sniper_execution._guard_pump_buy_cost", new=AsyncMock()), patch("sniper_execution._send_signed_rpc", side_effect=relay):
            result = await execute_pumpportal_local_trade(**self.kwargs, before_broadcast=reserve)
        signature = str(self.tx.signatures[0])
        self.assertEqual(events, [("reserve", signature), ("relay", signature)])
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["signature"], signature)
        build.assert_awaited_once()

    async def test_failed_reservation_never_sends(self):
        from sniper_execution import execute_pumpportal_local_trade
        reserve = AsyncMock(side_effect=LiveExecutionError("database_unavailable"))
        with patch.dict(os.environ, {"SNIPER_LIVE_TRADING_ENABLED": "true", "HELIUS_RPC_URL": "https://rpc.invalid"}), patch("sniper_execution._build_signed_pumpportal_transaction", new=AsyncMock(return_value=bytes(self.tx))), patch("sniper_execution._guard_pump_buy_cost", new=AsyncMock()), patch("sniper_execution._send_signed_rpc", new=AsyncMock()) as relay:
            with self.assertRaisesRegex(LiveExecutionError, "database_unavailable"):
                await execute_pumpportal_local_trade(**self.kwargs, before_broadcast=reserve)
        relay.assert_not_awaited()
