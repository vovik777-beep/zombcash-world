import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from sniper_live_lifecycle import (
    _entry_fill_price_drift_bps,
    _first_launch_event_is_fresh,
    reconcile_confirmed_live_orders,
    reconcile_unknown_live_orders,
    submit_live_order,
)
from sniper_execution import LiveExecutionDisabled, LiveExecutionError


MINT = "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump"
ORDER_ID = "11111111-1111-4111-8111-111111111111"
POSITION_ID = "22222222-2222-4222-8222-222222222222"
WALLET = "11111111111111111111111111111111"
DUMMY_KEY_MATERIAL = "test-secret-never-return-this"



class FailedSignedSellReconciliationTests(unittest.IsolatedAsyncioTestCase):
    async def test_chain_confirmed_failed_sell_is_promoted_and_fill_applied(self):
        calls = []
        signature = "1" * 88

        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_failed_signed_sell_orders":
                return [{
                    "order_id": ORDER_ID, "telegram_id": 123456789,
                    "mint": MINT, "signature": signature, "chain_slot": 321,
                    "position_id": POSITION_ID, "expected_quantity": "123.45",
                }]
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "walletId": "33333333-3333-4333-8333-333333333333",
                    "publicKey": WALLET, "orderStatus": "failed",
                    "signature": signature,
                }
            if path == "rpc/sniper_live_order_transition":
                return {"orderId": ORDER_ID, "status": payload["p_status"]}
            if path == "rpc/sniper_live_failed_sell_reconciliation_touch":
                return None
            raise AssertionError(path)

        status_fetcher = AsyncMock(return_value={
            "confirmationStatus": "confirmed", "err": None, "slot": 321,
        })
        apply_fill = AsyncMock(return_value=True)
        with patch("sniper_live_lifecycle._apply_confirmed_fill", new=apply_fill):
            from sniper_live_lifecycle import reconcile_failed_signed_sell_orders
            result = await reconcile_failed_signed_sell_orders(
                request, signature_status_fetcher=status_fetcher,
            )

        self.assertEqual(result["checked"], 1)
        self.assertEqual(result["confirmed"], 1)
        self.assertEqual(result["applied"], 1)
        transition = next(payload for path, payload in calls if path == "rpc/sniper_live_order_transition")
        self.assertEqual(transition["p_status"], "confirmed")
        self.assertEqual(transition["p_error_code"], "chain_reconciled_confirmed")
        apply_fill.assert_awaited_once()

    async def test_unconfirmed_failed_sell_is_never_promoted(self):
        calls = []
        signature = "1" * 88

        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_failed_signed_sell_orders":
                return [{
                    "order_id": ORDER_ID, "telegram_id": 123456789,
                    "mint": MINT, "signature": signature, "chain_slot": None,
                    "position_id": POSITION_ID, "expected_quantity": "123.45",
                }]
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "walletId": "33333333-3333-4333-8333-333333333333",
                    "publicKey": WALLET, "orderStatus": "failed",
                    "signature": signature,
                }
            if path == "rpc/sniper_live_failed_sell_reconciliation_touch":
                return None
            raise AssertionError(path)

        status_fetcher = AsyncMock(return_value=None)
        transaction_fetcher = AsyncMock(return_value=None)
        from sniper_live_lifecycle import reconcile_failed_signed_sell_orders
        result = await reconcile_failed_signed_sell_orders(
            request, signature_status_fetcher=status_fetcher,
            transaction_fetcher=transaction_fetcher,
        )

        self.assertEqual(result["checked"], 1)
        self.assertEqual(result["confirmed"], 0)
        self.assertEqual(result["pending"], 1)
        self.assertFalse(any(path == "rpc/sniper_live_order_transition" for path, _ in calls))


    async def test_chain_failed_signed_sell_zero_balance_closes_external(self):
        calls = []
        signature = "1" * 88

        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_failed_signed_sell_orders":
                return [{
                    "order_id": ORDER_ID, "telegram_id": 123456789,
                    "mint": MINT, "signature": signature, "chain_slot": 321,
                    "position_id": POSITION_ID, "expected_quantity": "123.45",
                }]
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "walletId": "33333333-3333-4333-8333-333333333333",
                    "publicKey": WALLET, "orderStatus": "failed",
                    "signature": signature,
                }
            if path == "rpc/sniper_live_position_close_external_zero_balance":
                return {"closed": True, "closeReason": "external_balance_zero_reconciled"}
            if path == "rpc/sniper_live_failed_sell_reconciliation_touch":
                return None
            raise AssertionError(path)

        status_fetcher = AsyncMock(return_value={
            "confirmationStatus": "finalized",
            "err": {"InstructionError": [0, 1]},
            "slot": 321,
        })
        balance_fetcher = AsyncMock(return_value={
            "amount": "0", "rawAmount": "0", "decimals": 6,
        })
        from sniper_live_lifecycle import reconcile_failed_signed_sell_orders
        with patch("sniper_live_lifecycle.get_wallet_token_balance", new=balance_fetcher):
            result = await reconcile_failed_signed_sell_orders(
                request, signature_status_fetcher=status_fetcher,
            )

        self.assertEqual(result["closed"], 1)
        close_payload = next(payload for path, payload in calls
                             if path == "rpc/sniper_live_position_close_external_zero_balance")
        self.assertTrue(close_payload["p_chain_failure_verified"])
        self.assertEqual(close_payload["p_observed_raw_amount"], "0")

    async def test_chain_failed_signed_sell_with_positive_balance_stays_open(self):
        calls = []
        signature = "1" * 88

        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_failed_signed_sell_orders":
                return [{
                    "order_id": ORDER_ID, "telegram_id": 123456789,
                    "mint": MINT, "signature": signature, "chain_slot": 321,
                    "position_id": POSITION_ID, "expected_quantity": "123.45",
                }]
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "walletId": "33333333-3333-4333-8333-333333333333",
                    "publicKey": WALLET, "orderStatus": "failed",
                    "signature": signature,
                }
            if path == "rpc/sniper_live_failed_sell_reconciliation_touch":
                return None
            raise AssertionError(path)

        status_fetcher = AsyncMock(return_value={
            "confirmationStatus": "finalized",
            "err": {"InstructionError": [0, 1]},
            "slot": 321,
        })
        balance_fetcher = AsyncMock(return_value={
            "amount": "123.45", "rawAmount": "123450000", "decimals": 6,
        })
        from sniper_live_lifecycle import reconcile_failed_signed_sell_orders
        with patch("sniper_live_lifecycle.get_wallet_token_balance", new=balance_fetcher):
            result = await reconcile_failed_signed_sell_orders(
                request, signature_status_fetcher=status_fetcher,
            )

        self.assertEqual(result["closed"], 0)
        self.assertFalse(any(path == "rpc/sniper_live_position_close_external_zero_balance"
                             for path, _ in calls))

    async def test_unsigned_failed_sell_zero_balance_closes_external(self):
        calls = []

        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_failed_unsigned_sell_orders":
                return [{
                    "order_id": ORDER_ID, "telegram_id": 123456789,
                    "mint": MINT, "position_id": POSITION_ID,
                    "expected_quantity": "123.45",
                }]
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "walletId": "33333333-3333-4333-8333-333333333333",
                    "publicKey": WALLET, "orderStatus": "failed",
                    "signature": None,
                }
            if path == "rpc/sniper_live_position_close_external_zero_balance":
                return {"closed": True, "closeReason": "external_balance_zero_reconciled"}
            if path == "rpc/sniper_live_failed_sell_reconciliation_touch":
                return None
            raise AssertionError(path)

        balance_fetcher = AsyncMock(return_value={
            "amount": "0", "rawAmount": "0", "decimals": 6,
        })
        from sniper_live_lifecycle import reconcile_failed_unsigned_sell_orders
        with patch("sniper_live_lifecycle.get_wallet_token_balance", new=balance_fetcher):
            result = await reconcile_failed_unsigned_sell_orders(request)

        self.assertEqual(result["closed"], 1)
        close_payload = next(payload for path, payload in calls
                             if path == "rpc/sniper_live_position_close_external_zero_balance")
        self.assertFalse(close_payload["p_chain_failure_verified"])


class LiveLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def test_first_launch_event_freshness_uses_10s_age_and_5s_future_skew(self):
        now = datetime(2026, 12, 26, 21, 0, 0, tzinfo=timezone.utc)
        self.assertTrue(_first_launch_event_is_fresh(now.isoformat(), now=now))
        self.assertTrue(_first_launch_event_is_fresh((now - timedelta(seconds=10)).isoformat(), now=now))
        self.assertFalse(_first_launch_event_is_fresh((now - timedelta(seconds=10, microseconds=1)).isoformat(), now=now))
        self.assertTrue(_first_launch_event_is_fresh((now + timedelta(seconds=5)).isoformat(), now=now))
        self.assertFalse(_first_launch_event_is_fresh((now + timedelta(seconds=5, microseconds=1)).isoformat(), now=now))
        self.assertFalse(_first_launch_event_is_fresh("not-a-timestamp", now=now))
        self.assertFalse(_first_launch_event_is_fresh(None, now=now))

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
        return 200_000_000

    def make_supabase(self, prepared_status="prepared", settings=None):
        calls = []
        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_user_settings_get":
                return settings or {"enabled": True, "mode": "live", "live_armed": True, "exclude_mayhem": False, "max_slippage_bps": 300}
            if path in {"rpc/sniper_live_order_prepare", "rpc/sniper_live_boost_listing_order_prepare_v2", "rpc/sniper_live_pre_launch_order_prepare"}:
                return {"orderId": "22222222-2222-4222-8222-222222222222", "walletId": "33333333-3333-4333-8333-333333333333", "status": prepared_status}
            if path == "rpc/sniper_live_order_set_source_attribution":
                return True
            if path == "rpc/sniper_live_order_set_execution_route":
                return True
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


    async def test_signatureless_broadcast_ignores_same_mint_activity_before_broadcast(self):
        calls = []
        broadcast = (datetime.now(timezone.utc) - timedelta(minutes=5)).replace(microsecond=0)
        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_unknown_orders":
                return [{
                    "order_id": ORDER_ID, "telegram_id": 123456789,
                    "mint": MINT, "side": "sell", "signature": None,
                    "status": "broadcasting",
                    "created_at": broadcast.isoformat(),
                }]
            if path == "rpc/sniper_live_order_wallet_get":
                return {"walletId": "33333333-3333-4333-8333-333333333333",
                        "publicKey": WALLET, "status": "active", "custodyMode": "managed"}
            if path == "rpc/sniper_live_order_transition":
                return {"status": payload["p_status"]}
            if path == "rpc/sniper_live_order_unknown_reconciliation_touch":
                return None
            raise AssertionError(path)

        async def history_fetcher(public_key, since):
            self.assertEqual(public_key, WALLET)
            self.assertGreaterEqual(since, int(broadcast.timestamp()) - 5)
            # The RPC may return a prior same-mint SELL in its lookback.
            # Its block time is before this order's broadcast and must be ignored.
            return {"signatures": [{
                "signature": "prior-sell-signature", "slot": 100,
                "blockTime": int(broadcast.timestamp()) - 10, "err": None,
            }], "complete": True}

        async def transaction_fetcher(signature):
            raise AssertionError("pre-broadcast transaction must not be inspected")

        with patch("sniper_live_lifecycle.fetch_wallet_signatures_since_with_status", new=history_fetcher):
            result = await reconcile_unknown_live_orders(
                request, transaction_fetcher=transaction_fetcher,
            )
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["pending"], 0)
        transition = next(payload for path, payload in calls if path == "rpc/sniper_live_order_transition")
        self.assertEqual(transition["p_status"], "failed")
        self.assertEqual(
            transition["p_error_code"],
            "signatureless_order_absent_from_complete_wallet_history",
        )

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

    async def test_reconciler_persists_verified_token_quote_fill_atomically(self):
        calls = []
        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_unfilled_confirmed_orders":
                return [{
                    "order_id": "22222222-2222-4222-8222-222222222222",
                    "telegram_id": 123456789, "signature": "usdc-sell-sig",
                    "mint": MINT, "side": "sell", "chain_slot": 124,
                }]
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
                    MINT,
                ],
                "instructions": [{
                    "programIdIndex": 5,
                    "accounts": [3, 0, 1, 2, 4, 6, 7],
                    "data": "9Zq9ZwMbe2bwmBV365bGPjEtGoVkpyc3H",
                }],
            }},
            "meta": {
                "err": None, "fee": 5000,
                "preBalances": [8_997_955_000, 2_039_280, 0, 0, 0, 0, 0, 0],
                "postBalances": [8_997_948_774, 0, 0, 0, 0, 0, 0, 0],
                "preTokenBalances": [{
                    "accountIndex": 1, "mint": MINT, "owner": WALLET,
                    "uiTokenAmount": {"amount": "1000", "decimals": 0, "uiAmountString": "1000"},
                }],
                "postTokenBalances": [{
                    "accountIndex": 2, "mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                    "owner": WALLET,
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
        fill_call = next(
            payload for path, payload in calls
            if path == "rpc/sniper_live_position_apply_fill_with_quote"
        )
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
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(
            [payload["p_status"] for path, payload in calls if path == "rpc/sniper_live_order_transition"],
            ["broadcasting", "submitted", "confirmed"],
        )


    async def test_sell_preflight_selects_explicit_pool_before_broadcast(self):
        request, calls = self.make_supabase()
        simulated = []
        executed = []

        async def token_balance_checker(public_key, mint):
            return {"amount": "1000", "decimals": 0}

        async def simulator(**kwargs):
            simulated.append(kwargs["pool"])
            if kwargs["pool"] == "auto":
                return {"ok": False, "error": {"InstructionError": [2, {"Custom": 6024}]}, "logs": ["custom program error: 0x1788"]}
            if kwargs["pool"] == "pump":
                return {"ok": True, "error": None, "logs": []}
            return {"ok": False, "error": "pool unavailable", "logs": []}

        async def executor(**kwargs):
            executed.append(kwargs)
            return {"status": "confirmed", "signature": "manual-sell-signature", "slot": 43}

        async def unavailable_jupiter(**kwargs):
            simulated.append("jupiter")
            return {"ok": False, "error": "route unavailable", "logs": []}

        async def unavailable_shrine(**kwargs):
            simulated.append("shrine")
            return {"ok": False, "error": "route unavailable", "logs": []}

        with patch("sniper_live_lifecycle.simulate_jupiter_sell", new=unavailable_jupiter), \
             patch("sniper_live_lifecycle.simulate_shrine_sell", new=unavailable_shrine):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="sell",
                amount=1000, supabase_request=request, executor=executor,
                token_balance_checker=token_balance_checker,
                balance_checker=self.balance_ok, allow_manual_exit=True,
                preflight_simulator=simulator,
            )

        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(simulated[0], "auto")
        self.assertIn("pump", simulated)
        self.assertEqual(executed[0]["pool"], "pump")
        self.assertEqual(executed[0]["amount"], 1000)
        self.assertLess(
            [path for path, _ in calls].index("rpc/sniper_live_order_prepare"),
            [path for path, _ in calls].index("rpc/sniper_live_order_transition"),
        )


    async def test_sell_skips_duplicate_preflight_when_engine_verified_route(self):
        request, calls = self.make_supabase()
        executed = []

        async def token_balance_checker(public_key, mint):
            return {"amount": "1000", "decimals": 0}

        async def executor(**kwargs):
            executed.append(kwargs)
            return {"status": "confirmed", "signature": "shrine-sell-signature", "slot": 45}

        with patch("sniper_live_lifecycle.simulate_shrine_sell", side_effect=AssertionError("duplicate preflight")):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="sell",
                amount=1000, supabase_request=request, executor=executor,
                token_balance_checker=token_balance_checker,
                balance_checker=self.balance_ok, allow_manual_exit=True,
                pool="shrine", preflight_verified=True,
            )

        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(executed[0]["pool"], "shrine")
        self.assertEqual(executed[0]["amount"], 1000)

    async def test_sell_uses_jupiter_after_all_pumpportal_routes_fail(self):
        request, calls = self.make_supabase()
        simulated = []
        executed = []

        async def token_balance_checker(public_key, mint):
            return {"amount": "1000", "decimals": 0}

        async def pumpportal_simulator(**kwargs):
            simulated.append(kwargs["pool"])
            if kwargs["pool"] == "auto":
                return {"ok": False, "error": {"InstructionError": [2, {"Custom": 6024}]}, "logs": ["custom program error: 0x1788"]}
            return {"ok": False, "error": "route unavailable", "logs": []}

        async def jupiter_simulator(**kwargs):
            simulated.append("jupiter")
            return {"ok": True, "error": None, "logs": [], "router": "metis"}

        async def executor(**kwargs):
            executed.append(kwargs)
            return {"status": "confirmed", "signature": "jupiter-sell-signature", "slot": 44}

        with patch("sniper_live_lifecycle.simulate_jupiter_sell", new=jupiter_simulator):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="sell",
                amount=1000, supabase_request=request, executor=executor,
                token_balance_checker=token_balance_checker,
                balance_checker=self.balance_ok, allow_manual_exit=True,
                preflight_simulator=pumpportal_simulator,
            )

        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(simulated[-1], "jupiter")
        self.assertEqual(executed[0]["pool"], "jupiter")
        self.assertEqual(executed[0]["amount"], 1000)

    async def test_manual_sell_override_does_not_allow_buy_when_global_switch_is_off(self):
        request, calls = self.make_supabase()
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=False):
            with self.assertRaises(LiveExecutionDisabled):
                await submit_live_order(
                    telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                    amount=0.01, supabase_request=request, allow_manual_exit=True,
                )
        self.assertEqual(calls, [])

    async def test_boost_listing_without_legacy_id_fails_closed(self):
        request, calls = self.make_supabase()
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True), patch("sniper_live_lifecycle._get_pump_curve_mayhem_status", new=AsyncMock(return_value=False)):
            with self.assertRaisesRegex(LiveExecutionError, "boost_listing_retry_identity_required"):
                await submit_live_order(
                    telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                    amount=0.005, supabase_request=request, pool="boost_listing",
                    balance_checker=self.balance_ok, lp_first_status="locked",
                )
        self.assertFalse(any("boost_listing_order_prepare" in path for path, _ in calls))

    async def test_boost_listing_uses_retry_aware_prepare_rpc_and_legacy_id(self):
        request, calls = self.make_supabase()
        async def executor(**kwargs):
            return {"status": "confirmed", "signature": "boost-retry-safe-signature", "slot": 42}
        legacy_id = "44444444-4444-4444-8444-444444444444"
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True), patch("sniper_live_lifecycle._get_pump_curve_mayhem_status", new=AsyncMock(return_value=False)):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                amount=0.005, supabase_request=request, executor=executor,
                balance_checker=self.balance_ok, pool="boost_listing",
                boost_legacy_client_order_id=legacy_id, lp_first_status="locked",
            )
        self.assertEqual(result["status"], "confirmed")
        self.assertFalse(any(path == "rpc/sniper_live_boost_listing_order_prepare" for path, _ in calls))
        payload = next(payload for path, payload in calls
                       if path == "rpc/sniper_live_boost_listing_order_prepare_v2")
        self.assertEqual(payload["p_client_order_id"], ORDER_ID)
        self.assertEqual(payload["p_legacy_client_order_id"], legacy_id)

    async def test_existing_non_prepared_order_is_never_rebroadcast(self):
        request, calls = self.make_supabase("broadcasting")
        async def executor(**kwargs):
            raise AssertionError("executor must not be called")
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                amount=0.01, supabase_request=request, executor=executor, balance_checker=self.balance_ok,
            )
        self.assertEqual(result["status"], "broadcasting")
        self.assertTrue(result["reused"])
        self.assertFalse(any(path == "rpc/sniper_live_order_wallet_secret" for path, _ in calls))

    async def test_buy_source_attribution_is_persisted_before_wallet_secret_access(self):
        request, calls = self.make_supabase()
        async def executor(**kwargs):
            return {"status": "confirmed", "signature": "source-attributed", "slot": 42}
        attribution = {
            "source_keys": ["dex_latest_boost", "telegram:gmgn"],
            "source_details": {"telegram:gmgn": {"event_id": "evt-1"}},
            "execution_route": "jupiter",
            "strategy": "boost_listing",
            "source_status": "attributed",
            "candidate_feed": "sniper_live_entry_candidates_mux_v2",
        }
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                amount=0.01, supabase_request=request, executor=executor,
                balance_checker=self.balance_ok, source_attribution=attribution,
            )
        paths = [path for path, _ in calls]
        self.assertLess(paths.index("rpc/sniper_live_order_set_source_attribution"),
                        paths.index("rpc/sniper_live_order_wallet_get"))
        self.assertLess(paths.index("rpc/sniper_live_order_set_source_attribution"),
                        paths.index("rpc/sniper_live_order_wallet_secret"))
        stored = next(payload for path, payload in calls if path == "rpc/sniper_live_order_set_source_attribution")
        self.assertEqual(stored["p_source_attribution"]["source_keys"], attribution["source_keys"])
        self.assertEqual(stored["p_source_attribution"]["strategy"], "boost_listing")
        self.assertEqual(result["status"], "confirmed")

    async def test_buy_actual_execution_route_is_updated_before_confirmation(self):
        request, calls = self.make_supabase()
        async def executor(**kwargs):
            return {"status": "confirmed", "signature": "first-launch-route", "slot": 43}
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                amount=0.01, supabase_request=request, executor=executor,
                balance_checker=self.balance_ok,
                source_attribution={
                    "source_keys": ["launch:shrine", "trade:shrine"],
                    "source_status": "attributed",
                    "candidate_feed": "sniper_first_launch_event_candidates",
                },
                entry_event_at=datetime.now(timezone.utc).isoformat(),
            )
        route_index = next(i for i, (path, _) in enumerate(calls)
                           if path == "rpc/sniper_live_order_set_execution_route")
        submitted_index = next(i for i, (path, payload) in enumerate(calls)
                               if path == "rpc/sniper_live_order_transition"
                               and payload.get("p_status") == "submitted")
        self.assertLess(route_index, submitted_index)
        route_payload = calls[route_index][1]
        self.assertEqual(route_payload["p_execution_route"], "first_launch_pumpportal")
        self.assertEqual(result["status"], "confirmed")

    async def test_first_launch_stale_event_stops_before_secret_and_executor(self):
        request, calls = self.make_supabase()
        async def executor(**kwargs):
            raise AssertionError("stale First Launch event must not reach executor")
        stale_event_at = (datetime.now(timezone.utc) - timedelta(seconds=11)).isoformat()
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                amount=0.01, supabase_request=request, executor=executor,
                balance_checker=self.balance_ok,
                source_attribution={
                    "source_keys": ["launch:shrine", "trade:shrine"],
                    "source_status": "attributed",
                    "candidate_feed": "sniper_first_launch_event_candidates",
                },
                entry_event_at=stale_event_at,
            )
        paths = [path for path, _ in calls]
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errorCode"], "first_launch_event_stale_before_broadcast")
        self.assertNotIn("rpc/sniper_live_order_wallet_secret", paths)

    async def test_profitability_capacity_is_a_safe_rejection_not_attribution_error(self):
        request, calls = self.make_supabase()
        async def bounded_request(method, path, payload=None):
            if path == "rpc/sniper_live_order_set_source_attribution_v2":
                calls.append((path, payload or {}))
                return {"accepted": False, "errorCode": "live_profitability_lane_capacity"}
            return await request(method, path, payload)
        async def executor(**kwargs):
            raise AssertionError("risk-rejected BUY must never sign")
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                amount=0.01, supabase_request=bounded_request, executor=executor,
                balance_checker=self.balance_ok,
                source_attribution={"strategy":"first_launch", "entry_risk_budget":{"lane":"first_launch","max_parallel":2,"basis":"route"}},
            )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errorCode"], "live_profitability_lane_capacity")
        paths = [path for path, _ in calls]
        self.assertNotIn("rpc/sniper_live_order_wallet_get", paths)
        self.assertNotIn("rpc/sniper_live_order_wallet_secret", paths)

    async def test_buy_source_attribution_failure_stops_before_wallet_access(self):
        request, calls = self.make_supabase()
        async def failing_request(method, path, payload=None):
            if path == "rpc/sniper_live_order_set_source_attribution":
                calls.append((path, payload or {}))
                return False
            return await request(method, path, payload)
        async def executor(**kwargs):
            raise AssertionError("executor must not be called when attribution persistence fails")
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                amount=0.01, supabase_request=failing_request, executor=executor,
                balance_checker=self.balance_ok,
                source_attribution={"source_keys": ["telegram:gmgn"]},
            )
        paths = [path for path, _ in calls]
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errorCode"], "live_source_attribution_persist_failed")
        self.assertNotIn("rpc/sniper_live_order_wallet_get", paths)
        self.assertNotIn("rpc/sniper_live_order_wallet_secret", paths)

    async def test_confirmed_execution_uses_broadcasting_lock_and_two_phase_confirmation(self):
        request, calls = self.make_supabase()
        async def executor(**kwargs):
            self.assertEqual(kwargs["public_key"], WALLET)
            self.assertEqual(kwargs["secret_key_base58"], DUMMY_KEY_MATERIAL)
            self.assertEqual(kwargs["max_slippage_bps"], 300)
            return {"status": "confirmed", "signature": "sig123", "slot": 42}
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                amount=0.01, supabase_request=request, executor=executor, balance_checker=self.balance_ok,
            )
        transitions = [payload["p_status"] for path, payload in calls if path == "rpc/sniper_live_order_transition"]
        self.assertEqual(transitions, ["broadcasting", "submitted", "confirmed"])
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["signature"], "sig123")
        self.assertNotIn(DUMMY_KEY_MATERIAL, repr(result))

    async def test_insufficient_wallet_balance_fails_before_secret_or_broadcast(self):
        request, calls = self.make_supabase()
        async def balance_checker(public_key):
            return 10_000_000
        async def executor(**kwargs):
            raise AssertionError("executor must not be called")
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                amount=0.01, supabase_request=request, executor=executor,
                balance_checker=balance_checker,
                token_balance_checker=lambda public_key, mint: asyncio.sleep(0, result={"amount": "1000", "decimals": 0}),
            )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errorCode"], "insufficient_wallet_sol_balance")
        self.assertFalse(any(path == "rpc/sniper_live_order_wallet_secret" for path, _ in calls))

    async def test_live_buy_blocked_when_wallet_balance_below_001_sol_floor(self):
        request, calls = self.make_supabase()
        async def balance_checker(public_key):
            return 9_999_999  # one lamport below the 0.01 SOL minimum
        async def executor(**kwargs):
            raise AssertionError("BUY executor must not run below the wallet floor")
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                amount=0.001, supabase_request=request, executor=executor,
                balance_checker=balance_checker,
                token_balance_checker=lambda public_key, mint: asyncio.sleep(0, result={"amount": "1000", "decimals": 0}),
            )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errorCode"], "insufficient_wallet_sol_balance")
        self.assertFalse(any(path == "rpc/sniper_live_order_wallet_secret" for path, _ in calls))

    async def test_live_buy_allows_small_wallet_above_trade_plus_ata_rent_reserve(self):
        request, calls = self.make_supabase()
        async def balance_checker(public_key):
            # 0.0135 SOL covers the 0.01 BUY, 0.003 ATA/rent reserve and fee.
            return 13_500_000
        async def executor(**kwargs):
            return {"status": "confirmed", "signature": "small-wallet-buy", "slot": 43}
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                amount=0.01, supabase_request=request, executor=executor,
                balance_checker=balance_checker,
                token_balance_checker=lambda public_key, mint: asyncio.sleep(0, result={"amount": "1000", "decimals": 0}),
            )
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["signature"], "small-wallet-buy")
        self.assertTrue(any(path == "rpc/sniper_live_order_wallet_secret" for path, _ in calls))

    async def test_sell_requires_native_sol_for_network_and_priority_fees(self):
        request, calls = self.make_supabase()
        async def balance_checker(public_key):
            return 10_000
        async def executor(**kwargs):
            raise AssertionError("executor must not be called without SOL for fees")
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="sell",
                amount=1000, supabase_request=request, executor=executor,
                balance_checker=balance_checker,
                token_balance_checker=lambda public_key, mint: asyncio.sleep(0, result={"amount": "1000", "decimals": 0}),
            )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errorCode"], "insufficient_wallet_sol_balance")
        self.assertFalse(any(path == "rpc/sniper_live_order_wallet_secret" for path, _ in calls))

    async def test_production_buy_reserves_signature_before_relay_and_does_not_submit_twice(self):
        request, calls = self.make_supabase()
        async def executor(**kwargs):
            await kwargs["before_broadcast"]("verified-signature", None, "pumpportal")
            submitted = [p for path, p in calls if path == "rpc/sniper_live_order_transition" and p["p_status"] == "submitted"]
            self.assertEqual(len(submitted), 1)
            self.assertEqual(submitted[0]["p_signature"], "verified-signature")
            return {"status": "confirmed", "signature": "verified-signature", "slot": 43}
        with patch("sniper_live_lifecycle.execute_pumpportal_local_trade", executor), patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True), patch("sniper_live_lifecycle._apply_confirmed_fill", new=AsyncMock(return_value=True)):
            result = await submit_live_order(telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy", amount=0.01, supabase_request=request, executor=executor, balance_checker=self.balance_ok)
        self.assertEqual(result["status"], "confirmed")
        transitions = [p["p_status"] for path, p in calls if path == "rpc/sniper_live_order_transition"]
        self.assertEqual(transitions, ["broadcasting", "submitted", "confirmed"])

    async def test_unknown_execution_is_persisted_and_not_retried(self):
        request, calls = self.make_supabase()
        async def executor(**kwargs):
            return {"status": "unknown", "signature": "sig-unknown", "errorCode": "confirmation_timeout"}
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                amount=0.01, supabase_request=request, executor=executor, balance_checker=self.balance_ok,
            )
        transitions = [payload["p_status"] for path, payload in calls if path == "rpc/sniper_live_order_transition"]
        self.assertEqual(transitions, ["broadcasting", "unknown"])
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["signature"], "sig-unknown")

    async def test_executor_is_not_called_when_broadcast_lock_fails(self):
        async def request(method, path, payload=None):
            if path == "rpc/sniper_user_settings_get":
                return {"enabled": True, "mode": "live", "live_armed": True, "max_slippage_bps": 300}
            if path == "rpc/sniper_live_order_prepare":
                return {"orderId": "22222222-2222-4222-8222-222222222222", "status": "prepared"}
            if path == "rpc/sniper_live_order_wallet_get":
                return {"walletId": "33333333-3333-4333-8333-333333333333", "publicKey": WALLET, "status": "active", "custodyMode": "managed"}
            if path == "rpc/sniper_live_order_wallet_secret":
                return DUMMY_KEY_MATERIAL
            if path == "rpc/sniper_live_order_transition":
                raise RuntimeError("database unavailable")
            raise AssertionError("unexpected RPC: " + path)
        async def executor(**kwargs):
            raise AssertionError("broadcast must not start without the DB lock")
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True):
            with self.assertRaises(RuntimeError):
                await submit_live_order(
                    telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                    amount=0.01, supabase_request=request, executor=executor, balance_checker=self.balance_ok,
                )

    async def test_disarmed_user_can_still_submit_sell_exit(self):
        request, calls = self.make_supabase(settings={
            "enabled": False, "mode": "paper", "live_armed": False, "max_slippage_bps": 500,
        })
        async def executor(**kwargs):
            self.assertEqual(kwargs["side"], "sell")
            self.assertEqual(kwargs["max_slippage_bps"], 500)
            return {"status": "confirmed", "signature": "sell-sig", "slot": 77}
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="sell",
                amount=1000, supabase_request=request, executor=executor,
                balance_checker=self.balance_ok,
                token_balance_checker=lambda public_key, mint: asyncio.sleep(0, result={"amount": "1000", "decimals": 0}),
            )
        self.assertEqual(result["status"], "confirmed")
        transitions = [payload["p_status"] for path, payload in calls if path == "rpc/sniper_live_order_transition"]
        self.assertEqual(transitions, ["broadcasting", "submitted", "confirmed"])

    async def test_disarmed_user_cannot_submit_new_buy(self):
        request, calls = self.make_supabase(settings={
            "enabled": False, "mode": "paper", "live_armed": False, "max_slippage_bps": 300,
        })
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True):
            with self.assertRaises(LiveExecutionDisabled):
                await submit_live_order(
                    telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                    amount=0.01, supabase_request=request,
                )
        self.assertFalse(any(path == "rpc/sniper_live_order_prepare" for path, _ in calls))

    async def test_zombcash_direct_buy_uses_narrow_prepare_and_skips_candidate_curve_gates(self):
        calls = []
        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_user_settings_get":
                return {"enabled": True, "mode": "live", "live_armed": True,
                        "buy_zombcash": True, "exclude_mayhem": True, "max_slippage_bps": 300}
            if path == "rpc/sniper_live_zombcash_direct_order_prepare":
                self.assertEqual(payload["p_mint"], "6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump")
                self.assertEqual(payload["p_side"], "buy")
                self.assertEqual(payload["p_amount_unit"], "sol")
                return {"orderId": "22222222-2222-4222-8222-222222222222",
                        "walletId": "33333333-3333-4333-8333-333333333333", "status": "prepared"}
            if path == "rpc/sniper_live_order_set_source_attribution":
                return True
            if path == "rpc/sniper_live_order_set_execution_route":
                return True
            if path == "rpc/sniper_live_order_wallet_get":
                return {"walletId": "33333333-3333-4333-8333-333333333333",
                        "publicKey": WALLET, "status": "active", "custodyMode": "managed"}
            if path == "rpc/sniper_live_order_wallet_secret":
                return DUMMY_KEY_MATERIAL
            if path == "rpc/sniper_live_order_transition":
                return {"orderId": payload["p_order_id"], "status": payload["p_status"],
                        "signature": payload.get("p_signature"), "errorCode": payload.get("p_error_code")}
            raise AssertionError("unexpected RPC: " + path)

        async def executor(**kwargs):
            self.assertEqual(kwargs["mint"], "6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump")
            self.assertEqual(kwargs["pool"], "zombcash_direct")
            self.assertIs(kwargs["require_reference_price"], False)
            return {"status": "failed", "errorCode": "test_executor_stop"}

        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True):
            with patch("sniper_live_lifecycle.live_buy_enabled", return_value=True):
                with patch("sniper_live_lifecycle._get_pump_curve_state", side_effect=AssertionError("direct lane must not query candidate curve")):
                    result = await submit_live_order(
                        telegram_id=123456789, client_order_id=ORDER_ID,
                        mint="6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump",
                        side="buy", amount=0.01, supabase_request=request,
                        executor=executor, balance_checker=self.balance_ok,
                        pool="zombcash_direct",
                        source_attribution={"source_keys": ["zombcash_direct"],
                                            "execution_route": "pump",
                                            "source_status": "direct_user_enabled"},
                    )
        self.assertEqual(result["status"], "failed")
        self.assertIn("rpc/sniper_live_zombcash_direct_order_prepare", [path for path, _ in calls])
        self.assertNotIn("rpc/sniper_live_order_prepare", [path for path, _ in calls])
        self.assertFalse(any(path == "rpc/sniper_live_order_prepare" for path, _ in calls))

    async def test_mayhem_live_buy_is_blocked_before_order_prepare(self):
        request, calls = self.make_supabase(settings={
            "enabled": True, "mode": "live", "live_armed": True,
            "exclude_mayhem": True, "max_slippage_bps": 300,
        })
        async def curve_state(mint, force_refresh=False):
            self.assertEqual(mint, MINT)
            self.assertTrue(force_refresh)
            return {
                "is_mayhem_mode": True,
                "complete": False,
                "real_quote_reserves": 1_000_000_000,
                "quote_mint": "So11111111111111111111111111111111111111112",
            }
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), \
             patch("sniper_live_lifecycle.live_buy_enabled", return_value=True), \
             patch("sniper_live_lifecycle._get_pump_curve_state", new=curve_state):
            with self.assertRaisesRegex(LiveExecutionDisabled, "mayhem_token_excluded"):
                await submit_live_order(
                    telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                    amount=0.01, supabase_request=request,
                )
        self.assertFalse(any(path == "rpc/sniper_live_order_prepare" for path, _ in calls))

    async def test_unverified_mayhem_status_fails_closed_before_order_prepare(self):
        request, calls = self.make_supabase(settings={
            "enabled": True, "mode": "live", "live_armed": True,
            "exclude_mayhem": True, "max_slippage_bps": 300,
        })
        async def curve_state(mint, force_refresh=False):
            return None
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), \
             patch("sniper_live_lifecycle.live_buy_enabled", return_value=True), \
             patch("sniper_live_lifecycle._get_pump_curve_state", new=curve_state):
            with self.assertRaisesRegex(LiveExecutionDisabled, "mayhem_status_unverified"):
                await submit_live_order(
                    telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                    amount=0.01, supabase_request=request,
                )
        self.assertFalse(any(path == "rpc/sniper_live_order_prepare" for path, _ in calls))

    async def test_low_real_curve_reserves_block_live_buy_before_order_prepare(self):
        request, calls = self.make_supabase(settings={
            "enabled": True, "mode": "live", "live_armed": True,
            "exclude_mayhem": False, "max_slippage_bps": 300,
        })
        async def low_reserve_curve(mint, force_refresh=False):
            return {
                "is_mayhem_mode": False,
                "complete": False,
                "real_quote_reserves": 100_000_000,
                "quote_mint": "So11111111111111111111111111111111111111112",
            }
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), \
             patch("sniper_live_lifecycle.live_buy_enabled", return_value=True), \
             patch("sniper_live_lifecycle._get_pump_curve_state", new=low_reserve_curve):
            with self.assertRaisesRegex(
                LiveExecutionDisabled, "pump_curve_real_reserves_below_minimum"
            ):
                await submit_live_order(
                    telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                    amount=0.005, supabase_request=request,
                )
        self.assertFalse(any(path == "rpc/sniper_live_order_prepare" for path, _ in calls))

    async def test_non_sol_quote_blocks_buy_before_order_preparation(self):
        request, calls = self.make_supabase()
        async def unsupported_curve(mint, force_refresh=False):
            return {
                "is_mayhem_mode": False,
                "complete": False,
                "real_quote_reserves": 1_000_000_000,
                "quote_mint": "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
            }
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), \
             patch("sniper_live_lifecycle.live_buy_enabled", return_value=True), \
             patch("sniper_live_lifecycle._get_pump_curve_state", new=unsupported_curve):
            with self.assertRaisesRegex(LiveExecutionDisabled, "pump_curve_non_sol_quote_unsupported"):
                await submit_live_order(
                    telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                    amount=0.005, supabase_request=request,
                )
        self.assertFalse(any(path == "rpc/sniper_live_order_prepare" for path, _ in calls))

    async def test_external_shrine_prelaunch_uses_same_order_prepare_without_pump_curve_lookup(self):
        request, calls = self.make_supabase(settings={
            "enabled": True, "mode": "live", "live_armed": True,
            "exclude_mayhem": False, "max_slippage_bps": 300,
        })
        async def executor(**kwargs):
            self.assertEqual(kwargs["pool"], "shrine")
            self.assertEqual(kwargs["side"], "buy")
            self.assertEqual(kwargs["amount"], 0.002)
            return {"status": "failed", "errorCode": "test_executor_stop"}

        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), \
             patch("sniper_live_lifecycle.live_buy_enabled", return_value=True), \
             patch("sniper_live_lifecycle._get_pump_curve_state", new=AsyncMock(side_effect=AssertionError("Pump curve must not be queried for BONK"))):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                amount=0.002, supabase_request=request, executor=executor,
                balance_checker=self.balance_ok, pre_launch_entry=True, pool="shrine",
                source_attribution={
                    "strategy": "pre_launch_entry",
                    "candidate_feed": "sniper_pre_launch_ready_targets",
                    "launch_protocol": "BONK",
                    "quote_mint": "So11111111111111111111111111111111111111112",
                    "event_source": "shrine",
                },
            )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errorCode"], "test_executor_stop")
        self.assertIn("rpc/sniper_live_pre_launch_order_prepare", [path for path, _ in calls])
        self.assertIn("rpc/sniper_live_order_set_execution_route", [path for path, _ in calls])

    async def test_prelaunch_usdc_quote_uses_atomic_jupiter_route(self):
        request, calls = self.make_supabase(settings={
            "enabled": True, "mode": "live", "live_armed": True,
            "exclude_mayhem": False, "max_slippage_bps": 300,
        })

        async def usdc_curve(mint, force_refresh=False):
            self.assertEqual(mint, MINT)
            self.assertTrue(force_refresh)
            return {
                "is_mayhem_mode": False,
                "complete": False,
                "real_token_reserves": 5_000_000_000,
                "real_quote_reserves": 1_000_000_000,
                "quote_mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
            }

        async def executor(**kwargs):
            self.assertEqual(kwargs["pool"], "jupiter")
            self.assertEqual(kwargs["amount"], 0.002)
            self.assertEqual(kwargs["required_quote_mint"],
                             "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")
            self.assertIs(kwargs["require_reference_price"], False)
            return {"status": "failed", "errorCode": "test_executor_stop"}

        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), \
             patch("sniper_live_lifecycle.live_buy_enabled", return_value=True), \
             patch("sniper_live_lifecycle._get_pump_curve_state", new=usdc_curve):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                amount=0.002, supabase_request=request, executor=executor,
                balance_checker=self.balance_ok, pre_launch_entry=True,
            )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errorCode"], "test_executor_stop")
        self.assertIn("rpc/sniper_live_pre_launch_order_prepare", [path for path, _ in calls])
        self.assertNotIn("pump_curve_non_sol_quote_unsupported",
                         [payload.get("p_error_code") for path, payload in calls
                          if path == "rpc/sniper_live_order_transition"])

    async def test_completed_curve_blocks_new_live_buy_before_order_prepare(self):
        request, calls = self.make_supabase(settings={
            "enabled": True, "mode": "live", "live_armed": True,
            "exclude_mayhem": False, "max_slippage_bps": 300,
        })
        async def completed_curve(mint, force_refresh=False):
            return {
                "is_mayhem_mode": False,
                "complete": True,
                "real_quote_reserves": 2_000_000_000,
            }
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), \
             patch("sniper_live_lifecycle.live_buy_enabled", return_value=True), \
             patch("sniper_live_lifecycle._get_pump_curve_state", new=completed_curve):
            with self.assertRaisesRegex(
                LiveExecutionDisabled, "pump_curve_already_completed"
            ):
                await submit_live_order(
                    telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                    amount=0.005, supabase_request=request,
                )
        self.assertFalse(any(path == "rpc/sniper_live_order_prepare" for path, _ in calls))

    async def test_execution_error_marks_order_failed(self):
        request, calls = self.make_supabase()
        async def executor(**kwargs):
            raise LiveExecutionError("pumpportal_transaction_build_failed")
        with patch("sniper_live_lifecycle.live_execution_enabled", return_value=True), patch("sniper_live_lifecycle.live_buy_enabled", return_value=True):
            with self.assertLogs("zombcash.sniper.live_lifecycle", level="WARNING") as captured:
                result = await submit_live_order(
                    telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="buy",
                    amount=0.01, supabase_request=request, executor=executor, balance_checker=self.balance_ok,
                )
        transitions = [payload["p_status"] for path, payload in calls if path == "rpc/sniper_live_order_transition"]
        self.assertEqual(transitions, ["broadcasting", "failed"])
        self.assertEqual(result["status"], "failed")
        self.assertIn("order_id=", captured.output[0])
        self.assertIn("error_code=pumpportal_transaction_build_failed", captured.output[0])


    async def test_sell_uses_positive_canonical_ata_when_owner_enumeration_is_inconclusive(self):
        request, calls = self.make_supabase()
        executed = []

        async def token_balance_checker(public_key, mint):
            raise LiveExecutionError("solana_token_balance_response_invalid")

        async def canonical_balance(public_key, mint):
            self.assertEqual(public_key, WALLET)
            self.assertEqual(mint, MINT)
            return {
                "amount": "125.5",
                "rawAmount": "125500",
                "decimals": 3,
                "balanceScope": "canonical_positive_lower_bound",
            }

        async def executor(**kwargs):
            executed.append(kwargs)
            return {"status": "failed", "errorCode": "test_executor_stop"}

        with patch("sniper_live_lifecycle.get_positive_canonical_sell_balance", new=canonical_balance):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="sell",
                amount=125.5, supabase_request=request, executor=executor,
                token_balance_checker=token_balance_checker,
                balance_checker=self.balance_ok, allow_manual_exit=True,
                pool="shrine", preflight_verified=True,
            )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errorCode"], "test_executor_stop")
        self.assertEqual(len(executed), 1)
        self.assertEqual(executed[0]["amount"], 125.5)
        self.assertEqual(executed[0]["pool"], "shrine")


    async def test_sell_rejects_changed_balance_after_verified_preflight(self):
        request, calls = self.make_supabase()
        executed = []

        async def token_balance_checker(public_key, mint):
            raise LiveExecutionError("solana_token_balance_response_invalid")

        async def canonical_balance(public_key, mint):
            self.assertEqual(public_key, WALLET)
            self.assertEqual(mint, MINT)
            return {
                "amount": "125.5",
                "rawAmount": "125500",
                "decimals": 3,
                "balanceScope": "canonical_positive_lower_bound",
            }

        async def executor(**kwargs):
            executed.append(kwargs)
            return {"status": "failed", "errorCode": "test_executor_stop"}

        with patch("sniper_live_lifecycle.get_positive_canonical_sell_balance", new=canonical_balance):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="sell",
                amount=1000, supabase_request=request, executor=executor,
                token_balance_checker=token_balance_checker,
                balance_checker=self.balance_ok, allow_manual_exit=True,
                pool="shrine", preflight_verified=True,
            )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errorCode"], "sell_balance_changed_after_preflight")
        self.assertEqual(executed, [])

    async def test_sell_balance_fallback_fails_closed_when_canonical_ata_cannot_be_proven(self):
        request, calls = self.make_supabase()
        executed = []

        async def token_balance_checker(public_key, mint):
            raise LiveExecutionError("solana_token_balance_parse_failed")

        async def canonical_balance(public_key, mint):
            raise LiveExecutionError("canonical_sell_balance_unverified")

        async def executor(**kwargs):
            executed.append(kwargs)
            return {"status": "confirmed"}

        with patch("sniper_live_lifecycle.get_positive_canonical_sell_balance", new=canonical_balance):
            result = await submit_live_order(
                telegram_id=1, client_order_id=ORDER_ID, mint=MINT, side="sell",
                amount=1000, supabase_request=request, executor=executor,
                token_balance_checker=token_balance_checker,
                balance_checker=self.balance_ok, allow_manual_exit=True,
                pool="shrine", preflight_verified=True,
            )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errorCode"], "wallet_token_balance_check_failed")
        self.assertEqual(executed, [])
        # The prepared-order failure helper may use a dedicated RPC; the
        # important safety assertion is that no executor/broadcast was reached.

if __name__ == "__main__":
    unittest.main()
