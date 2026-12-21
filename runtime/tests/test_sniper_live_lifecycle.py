import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from sniper_live_lifecycle import (
    _entry_fill_price_drift_bps,
    reconcile_confirmed_live_orders,
    reconcile_unknown_live_orders,
    submit_live_order,
)
from sniper_execution import LiveExecutionDisabled, LiveExecutionError


MINT = "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump"
ORDER_ID = "11111111-1111-4111-8111-111111111111"
WALLET = "11111111111111111111111111111111"
DUMMY_KEY_MATERIAL = "test-secret-never-return-this"


class LiveLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        async def verified_safe_curve(mint, force_refresh=False):
            return {
                "is_mayhem_mode": False,
                "complete": False,
                "real_quote_reserves": 1_000_000_000,
                "quote_mint": "So11111111111111111111111111111111111111112",
            }
        self.curve_state_patcher = patch(
            "sniper_live_lifecycle._get_pump_curve_state", new=verified_safe_curve
        )
        self.curve_state_patcher.start()
        self.addCleanup(self.curve_state_patcher.stop)

    def test_confirmed_buy_price_drift_is_measured_without_quote_lookup(self):
        self.assertEqual(_entry_fill_price_drift_bps("0.001", {
            "solAmount": "1.1", "tokenAmount": "1000",
        }), 1000.0)
        self.assertEqual(_entry_fill_price_drift_bps("0.001", {
            "solAmount": "0.98", "tokenAmount": "1000",
        }), -200.0)
        for reference, amount, tokens in (
            (None, 1, 1000), (0, 1, 1000), ("NaN", 1, 1000),
            (1, 1, 0), (1, float("inf"), 1), (1, -1, 1),
        ):
            self.assertIsNone(_entry_fill_price_drift_bps(reference, {
                "solAmount": amount, "tokenAmount": tokens,
            }))

    async def balance_ok(self, public_key):
        return 100_000_000

    def make_supabase(self, prepared_status="prepared", settings=None):
        calls = []
        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_user_settings_get":
                return settings or {"enabled": True, "mode": "live", "live_armed": True, "exclude_mayhem": False, "max_slippage_bps": 300}
            if path == "rpc/sniper_live_order_prepare":
                return {"orderId": "22222222-2222-4222-8222-222222222222", "walletId": "33333333-3333-4333-8333-333333333333", "status": prepared_status}
            if path == "rpc/sniper_live_order_wallet_get":
                return {"walletId": "33333333-3333-4333-8333-333333333333", "publicKey": WALLET, "status": "active", "custodyMode": "managed"}
            if path == "rpc/sniper_live_order_wallet_secret":
                return DUMMY_KEY_MATERIAL
            if path == "rpc/sniper_live_order_fail_if_prepared":
                return True
            if path == "rpc/sniper_live_order_transition":
                return {
                    "orderId": "22222222-2222-4222-8222-222222222222",
                    "status": payload["p_status"],
                    "signature": payload.get("p_signature"),
                    "chainSlot": payload.get("p_chain_slot"),
                    "errorCode": payload.get("p_error_code"),
                }
            raise AssertionError("unexpected RPC: " + path)
        return request, calls


    async def test_signatureless_buy_reconciler_recovers_unique_confirmed_wallet_transaction(self):
        calls = []
        created = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_unknown_orders":
                return [{
                    "order_id": "22222222-2222-4222-8222-222222222222",
                    "telegram_id": 123456789, "mint": MINT, "side": "buy",
                    "signature": None, "created_at": created,
                }]
            if path == "rpc/sniper_live_order_wallet_get":
                return {"walletId": "33333333-3333-4333-8333-333333333333",
                        "publicKey": WALLET, "status": "active", "custodyMode": "managed"}
            if path == "rpc/sniper_live_order_transition":
                return {"status": payload["p_status"], "signature": payload.get("p_signature")}
            if path == "rpc/sniper_wallet_transaction_upsert":
                return None
            if path == "rpc/sniper_live_position_apply_fill":
                return {"positionId": "44444444-4444-4444-8444-444444444444", "status": "open"}
            if path == "rpc/sniper_live_order_unknown_reconciliation_touch":
                return None
            raise AssertionError(path)

        tx = {
            "slot": 123, "blockTime": int(datetime.now(timezone.utc).timestamp()),
            "transaction": {"message": {"accountKeys": [WALLET, "22222222222222222222222222222222"]}},
            "meta": {
                "err": None, "fee": 5000,
                "preBalances": [10_000_000_000, 0],
                "postBalances": [8_997_955_720, 2_039_280],
                "preTokenBalances": [],
                "postTokenBalances": [{
                    "accountIndex": 1, "mint": MINT, "owner": WALLET,
                    "uiTokenAmount": {"amount": "1000", "decimals": 0, "uiAmountString": "1000"},
                }],
            },
        }
        async def history_fetcher(public_key, since):
            self.assertEqual(public_key, WALLET)
            return {"signatures": [{"signature": "recovered-buy-signature", "slot": 123,
                     "blockTime": int(datetime.now(timezone.utc).timestamp()), "err": None}], "complete": True}
        async def transaction_fetcher(signature):
            self.assertEqual(signature, "recovered-buy-signature")
            return tx

        with patch("sniper_live_lifecycle.fetch_wallet_signatures_since_with_status", new=history_fetcher):
            result = await reconcile_unknown_live_orders(
                request, transaction_fetcher=transaction_fetcher,
            )
        self.assertEqual(result["confirmed"], 1)
        self.assertEqual(result["pending"], 0)
        transition = next(payload for path, payload in calls if path == "rpc/sniper_live_order_transition")
        self.assertEqual(transition["p_status"], "confirmed")
        self.assertEqual(transition["p_signature"], "recovered-buy-signature")
        applied = next(payload for path, payload in calls if path == "rpc/sniper_live_position_apply_fill")
        self.assertEqual(applied["p_sol_amount"], "1")

    async def test_signatureless_broadcasting_buy_uses_submitted_before_confirmed(self):
        calls = []
        created = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_unknown_orders":
                return [{
                    "order_id": "22222222-2222-4222-8222-222222222222",
                    "telegram_id": 123456789, "mint": MINT, "side": "buy",
                    "signature": None, "status": "broadcasting", "created_at": created,
                }]
            if path == "rpc/sniper_live_order_wallet_get":
                return {"walletId": "33333333-3333-4333-8333-333333333333",
                        "publicKey": WALLET, "status": "active", "custodyMode": "managed"}
            if path == "rpc/sniper_live_order_transition":
                return {"status": payload["p_status"], "signature": payload.get("p_signature")}
            if path == "rpc/sniper_wallet_transaction_upsert":
                return None
            if path == "rpc/sniper_live_position_apply_fill":
                return {"positionId": "44444444-4444-4444-8444-444444444444", "status": "open"}
            if path == "rpc/sniper_live_order_unknown_reconciliation_touch":
                return None
            raise AssertionError(path)
        tx = {
            "slot": 123, "blockTime": int(datetime.now(timezone.utc).timestamp()),
            "transaction": {"message": {"accountKeys": [WALLET, "22222222222222222222222222222222"]}},
            "meta": {
                "err": None, "fee": 5000,
                "preBalances": [10_000_000_000, 0],
                "postBalances": [8_997_955_720, 2_039_280],
                "preTokenBalances": [],
                "postTokenBalances": [{
                    "accountIndex": 1, "mint": MINT, "owner": WALLET,
                    "uiTokenAmount": {"amount": "1000", "decimals": 0, "uiAmountString": "1000"},
                }],
            },
        }
        async def history_fetcher(public_key, since):
            return {"signatures": [{"signature": "recovered-buy-signature", "slot": 123,
                     "blockTime": int(datetime.now(timezone.utc).timestamp()), "err": None}], "complete": True}
        async def transaction_fetcher(signature):
            return tx
        with patch("sniper_live_lifecycle.fetch_wallet_signatures_since_with_status", new=history_fetcher):
            result = await reconcile_unknown_live_orders(request, transaction_fetcher=transaction_fetcher)
        self.assertEqual(result["confirmed"], 1)
        transitions = [payload["p_status"] for path, payload in calls if path == "rpc/sniper_live_order_transition"]
        self.assertEqual(transitions, ["submitted", "confirmed"])

    async def test_unknown_reconciler_promotes_confirmed_signature_without_resending(self):
        calls = []
        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_unknown_orders":
                return [{"order_id": "22222222-2222-4222-8222-222222222222", "signature": "sig"}]
            if path == "rpc/sniper_live_order_transition":
                return {"status": payload["p_status"], "signature": payload["p_signature"]}
            if path == "rpc/sniper_live_order_unknown_reconciliation_touch":
                return None
            raise AssertionError(path)
        async def status_fetcher(signature):
            self.assertEqual(signature, "sig")
            return {"err": None, "confirmationStatus": "confirmed", "slot": 321}
        result = await reconcile_unknown_live_orders(request, signature_status_fetcher=status_fetcher)
        self.assertEqual(result, {"checked": 1, "confirmed": 1, "failed": 0, "pending": 0, "errors": 0})
        transition = next(payload for path, payload in calls if path == "rpc/sniper_live_order_transition")
        self.assertEqual(transition["p_status"], "confirmed")
        self.assertEqual(transition["p_chain_slot"], 321)

    async def test_stale_submitted_order_is_confirmed_from_original_signature_without_resending(self):
        calls = []
        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_unknown_orders":
                return [{"order_id": ORDER_ID, "signature": "original-sig",
                         "status": "submitted", "side": "buy"}]
            if path == "rpc/sniper_live_order_transition":
                return {"status": payload["p_status"], "signature": payload["p_signature"]}
            if path == "rpc/sniper_live_order_unknown_reconciliation_touch":
                return None
            raise AssertionError(path)
        async def status_fetcher(signature):
            self.assertEqual(signature, "original-sig")
            return {"err": None, "confirmationStatus": "confirmed", "slot": 321}
        result = await reconcile_unknown_live_orders(request, signature_status_fetcher=status_fetcher)
        self.assertEqual(result["confirmed"], 1)
        transitions = [payload for path, payload in calls if path == "rpc/sniper_live_order_transition"]
        self.assertEqual([(x["p_status"], x["p_signature"]) for x in transitions],
                         [("confirmed", "original-sig")])

    async def test_unknown_reconciler_marks_failed_chain_transaction(self):
        calls = []
        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_unknown_orders":
                return [{"order_id": "22222222-2222-4222-8222-222222222222", "signature": "sig"}]
            return {"status": "failed"}
        async def status_fetcher(signature):
            return {"err": {"InstructionError": [0, "Custom"]}, "confirmationStatus": "confirmed", "slot": 321}
        result = await reconcile_unknown_live_orders(request, signature_status_fetcher=status_fetcher)
        self.assertEqual(result["failed"], 1)
        transition = next(payload for path, payload in calls if path == "rpc/sniper_live_order_transition")
        self.assertEqual(transition["p_status"], "failed")
        self.assertEqual(transition["p_error_code"], "chain_transaction_failed")

    async def test_unknown_reconciler_marks_verified_sell_failure_for_fast_recovery(self):
        calls = []
        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_unknown_orders":
                return [{"order_id": ORDER_ID, "signature": "sig", "side": "sell"}]
            return {"status": "failed"}
        async def status_fetcher(signature):
            return {"err": {"InstructionError": [0, "Custom"]}, "confirmationStatus": "confirmed", "slot": 321}
        result = await reconcile_unknown_live_orders(request, signature_status_fetcher=status_fetcher)
        self.assertEqual(result["failed"], 1)
        transition = next(payload for path, payload in calls if path == "rpc/sniper_live_order_transition")
        self.assertEqual(transition["p_error_code"], "confirmed_sell_chain_failure")

    async def test_unknown_reconciler_releases_expired_recent_blockhash_after_null_chain_lookups(self):
        calls = []
        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_unknown_orders":
                return [{
                    "order_id": "22222222-2222-4222-8222-222222222222",
                    "signature": "sig",
                    "created_at": (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(),
                }]
            if path == "rpc/sniper_live_order_transition":
                return {"status": payload["p_status"]}
            if path == "rpc/sniper_live_order_unknown_reconciliation_touch":
                return None
            raise AssertionError(path)
        async def status_fetcher(signature):
            return None
        async def transaction_fetcher(signature):
            return None
        result = await reconcile_unknown_live_orders(
            request, signature_status_fetcher=status_fetcher,
            transaction_fetcher=transaction_fetcher,
        )
        self.assertEqual(result, {"checked": 1, "confirmed": 0, "failed": 1, "pending": 0, "errors": 0})
        transition = next(payload for path, payload in calls if path == "rpc/sniper_live_order_transition")
        self.assertEqual(transition["p_status"], "failed")
        self.assertEqual(transition["p_error_code"], "signature_absent_after_blockhash_expiry")

    async def test_unknown_reconciler_keeps_processed_signature_pending(self):
        calls = []
        async def request(method, path, payload=None):
            calls.append(path)
            if path == "rpc/sniper_live_unknown_orders":
                return [{"order_id": "22222222-2222-4222-8222-222222222222", "signature": "sig"}]
            raise AssertionError(path)
        async def status_fetcher(signature):
            return {"err": None, "confirmationStatus": "processed", "slot": 321}
        async def transaction_fetcher(signature):
            self.assertEqual(signature, "sig")
            return None
        result = await reconcile_unknown_live_orders(
            request, signature_status_fetcher=status_fetcher,
            transaction_fetcher=transaction_fetcher,
        )
        self.assertEqual(result["pending"], 1)
        self.assertEqual(calls, ["rpc/sniper_live_unknown_orders", "rpc/sniper_live_order_unknown_reconciliation_touch"])

    async def test_unknown_reconciler_uses_transaction_lookup_when_status_is_missing(self):
        calls = []
        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_unknown_orders":
                return [{"order_id": "22222222-2222-4222-8222-222222222222", "signature": "sig"}]
            if path == "rpc/sniper_live_order_transition":
                return {"status": payload["p_status"]}
            if path == "rpc/sniper_live_order_unknown_reconciliation_touch":
                return None
            raise AssertionError(path)
        async def status_fetcher(signature):
            return None
        async def transaction_fetcher(signature):
            self.assertEqual(signature, "sig")
            return {"slot": 654, "meta": {"err": None}}
        result = await reconcile_unknown_live_orders(
            request, signature_status_fetcher=status_fetcher,
            transaction_fetcher=transaction_fetcher,
        )
        self.assertEqual(result, {"checked": 1, "confirmed": 1, "failed": 0, "pending": 0, "errors": 0})
        transition = next(payload for path, payload in calls if path == "rpc/sniper_live_order_transition")
        self.assertEqual(transition["p_status"], "confirmed")
        self.assertEqual(transition["p_chain_slot"], 654)

    async def test_unknown_reconciler_marks_transaction_meta_error_failed(self):
        calls = []
        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_unknown_orders":
                return [{"order_id": "22222222-2222-4222-8222-222222222222", "signature": "sig"}]
            if path == "rpc/sniper_live_order_transition":
                return {"status": payload["p_status"]}
            if path == "rpc/sniper_live_order_unknown_reconciliation_touch":
                return None
            raise AssertionError(path)
        async def status_fetcher(signature):
            return None
        async def transaction_fetcher(signature):
            return {"slot": 655, "meta": {"err": {"InstructionError": [0, "Custom"]}}}
        result = await reconcile_unknown_live_orders(
            request, signature_status_fetcher=status_fetcher,
            transaction_fetcher=transaction_fetcher,
        )
        self.assertEqual(result, {"checked": 1, "confirmed": 0, "failed": 1, "pending": 0, "errors": 0})
        transition = next(payload for path, payload in calls if path == "rpc/sniper_live_order_transition")
        self.assertEqual(transition["p_status"], "failed")
        self.assertEqual(transition["p_error_code"], "chain_transaction_failed")
        self.assertEqual(transition["p_chain_slot"], 655)

    async def test_reconciler_applies_confirmed_fill_once(self):
        calls = []
        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_unfilled_confirmed_orders":
                return [{"order_id": "22222222-2222-4222-8222-222222222222", "telegram_id": 123456789, "signature": "sig", "mint": MINT, "side": "buy", "chain_slot": 123}]
            if path == "rpc/sniper_live_order_wallet_get":
                return {"walletId": "33333333-3333-4333-8333-333333333333", "publicKey": WALLET, "status": "inactive", "custodyMode": "managed"}
            if path == "rpc/sniper_wallet_transaction_upsert":
                return None
            if path == "rpc/sniper_live_position_apply_fill":
                return {"positionId": "44444444-4444-4444-8444-444444444444", "status": "open"}
            if path == "rpc/sniper_live_order_fill_reconciliation_touch":
                return None
            if path == "rpc/sniper_live_order_unknown_reconciliation_touch":
                return None
            raise AssertionError(path)
        tx = {
            "slot": 123, "blockTime": 1788976012,
            "transaction": {"message": {"accountKeys": [WALLET, "22222222222222222222222222222222"]}},
            "meta": {
                "err": None, "fee": 5000,
                "preBalances": [10_000_000_000, 0],
                "postBalances": [8_997_955_720, 2_039_280],
                "preTokenBalances": [],
                "postTokenBalances": [{
                    "accountIndex": 1, "mint": MINT, "owner": WALLET,
                    "uiTokenAmount": {"amount": "1000", "decimals": 0, "uiAmountString": "1000"},
                }],
            },
        }
        async def fetcher(signature):
            self.assertEqual(signature, "sig")
            return tx
        result = await reconcile_confirmed_live_orders(request, transaction_fetcher=fetcher)
        self.assertEqual(result, {"checked": 1, "applied": 1, "pending": 0, "errors": 0})
        apply_call = next(payload for path, payload in calls if path == "rpc/sniper_live_position_apply_fill")
        self.assertEqual(apply_call["p_order_id"], "22222222-2222-4222-8222-222222222222")
        self.assertEqual(apply_call["p_token_amount"], "1000")
        wallet_tx_call = next(payload for path, payload in calls if path == "rpc/sniper_wallet_transaction_upsert")
        self.assertEqual(wallet_tx_call["p_net_lamports"], -1_002_044_280)
        self.assertEqual(wallet_tx_call["p_fee_lamports"], 5000)
        self.assertEqual(wallet_tx_call["p_direction"], "outgoing")
        call_paths = [path for path, _ in calls]
        self.assertLess(call_paths.index("rpc/sniper_wallet_transaction_upsert"), call_paths.index("rpc/sniper_live_position_apply_fill"))

    async def test_reconciler_persists_stablecoin_quote_fill_atomically(self):
        calls = []
        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_unfilled_confirmed_orders":
                return [{"order_id": "22222222-2222-4222-8222-222222222222", "telegram_id": 123456789, "signature": "usdc-sell-sig", "mint": MINT, "side": "sell", "chain_slot": 124}]
            if path == "rpc/sniper_live_order_wallet_get":
                return {"walletId": "33333333-3333-4333-8333-333333333333", "publicKey": WALLET}
            if path == "rpc/sniper_wallet_transaction_upsert":
                return None
            if path == "rpc/sniper_live_position_apply_fill_with_quote":
                return {"positionId": "44444444-4444-4444-8444-444444444444", "status": "open"}
            if path == "rpc/sniper_live_order_fill_reconciliation_touch":
                return None
            raise AssertionError(path)
        tx = {
            "slot": 124, "blockTime": 1788976012,
            "transaction": {"message": {
                "accountKeys": [
                    WALLET, "22222222222222222222222222222222",
                    "44444444444444444444444444444444",
                    "55555555555555555555555555555555",
                    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                    "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",
                    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
                ],
                "instructions": [{
                    "programIdIndex": 5,
                    "accounts": [3, 0, 1, 2, 4, 6],
                    "data": "1",
                }],
            }},
            "meta": {
                "err": None, "fee": 5000,
                "preBalances": [8_997_955_000, 2_039_280, 0, 0, 0, 0, 0],
                "postBalances": [8_997_948_774, 0, 0, 0, 0, 0, 0],
                "preTokenBalances": [{
                    "accountIndex": 1, "mint": MINT, "owner": WALLET,
                    "uiTokenAmount": {"amount": "1000", "decimals": 0, "uiAmountString": "1000"},
                }],
                "postTokenBalances": [{
                    "accountIndex": 2, "mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "owner": WALLET,
                    "uiTokenAmount": {"amount": "121571", "decimals": 6, "uiAmountString": "0.121571"},
                }],
                "innerInstructions": [{
                    "index": 0,
                    "instructions": [{
                        "programIdIndex": 6,
                        "accounts": [3, 2, 0],
                        "data": "3H7dHCFnzsMy",
                    }],
                }],
            },
        }
        async def fetcher(signature):
            self.assertEqual(signature, "usdc-sell-sig")
            return tx
        result = await reconcile_confirmed_live_orders(request, transaction_fetcher=fetcher)
        self.assertEqual(result, {"checked": 1, "applied": 1, "pending": 0, "errors": 0})
        fill_call = next(payload for path, payload in calls if path == "rpc/sniper_live_position_apply_fill_with_quote")
        self.assertEqual(fill_call["p_sol_amount"], "0")
        self.assertEqual(fill_call["p_quote_mint"], "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")
        self.assertEqual(fill_call["p_quote_amount"], "0.121571")
        self.assertEqual(fill_call["p_quote_decimals"], 6)
        self.assertFalse(any(path == "rpc/sniper_live_position_apply_fill" for path, _ in calls))

    async def test_reconciler_does_not_call_chain_when_no_confirmed_orders(self):
        calls = []
        async def request(method, path, payload=None):
            calls.append(path)
            return []
        async def fetcher(signature):
            raise AssertionError("no signatures to fetch")
        result = await reconcile_confirmed_live_orders(request, transaction_fetcher=fetcher)
        self.assertEqual(result, {"checked": 0, "applied": 0, "pending": 0, "errors": 0})
        self.assertEqual(calls, ["rpc/sniper_live_unfilled_confirmed_orders"])

    async def test_global_flag_blocks_before_order_creation(self):
        request, calls = self.make_supabase()
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=False):
            with self.assertRaises(LiveExecutionDisabled):
                await submit_live_order(
                    telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                    amount=0.01, supabase_request=request,
                )
        self.assertEqual(calls, [])

    async def test_explicit_manual_sell_is_allowed_when_global_automation_switch_is_off(self):
        request, calls = self.make_supabase()
        async def token_balance_checker(public_key, mint):
            self.assertEqual(public_key, WALLET)
            self.assertEqual(mint, MINT)
            return {"amount": "1000", "decimals": 0}
        async def executor(**kwargs):
            self.assertEqual(kwargs["side"], "sell")
            return {"status": "confirmed", "signature": "manual-sell-signature", "slot": 43}
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=False), patch("sniper_live_lifecycle.get_wallet_token_balance", new=token_balance_checker):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="sell",
                amount=1000, supabase_request=request, executor=executor,
                token_balance_checker=token_balance_checker,
                balance_checker=self.balance_ok,
                allow_manual_exit=True,
            )