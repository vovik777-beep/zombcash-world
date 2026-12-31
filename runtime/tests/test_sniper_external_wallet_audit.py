"""Regression checks for bounded, non-destructive external wallet reconciliation."""
import unittest
from unittest.mock import AsyncMock, patch
from datetime import datetime, timezone
import sniper_live_lifecycle as lifecycle


class ExternalWalletAuditTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.candidate = {
            "position_id": "position", "wallet_id": "wallet",
            "mint": "mint", "public_key": "owner",
            "expected_quantity": "10",
            "opened_at": "2026-12-31T10:00:00+00:00",
            "known_order_signatures": [], "reconciled_signatures": [], "events": [],
        }
        self.balance = {"rawAmount": "0", "decimals": 6, "amount": "0"}
        self.calls = []

    async def request(self, method, path, *, payload):
        self.calls.append((path, payload))
        if path.endswith("balance_mismatch_candidates"):
            return [self.candidate]
        if path.endswith("historical_external_sale_candidates"):
            return []
        if path.endswith("quarantine_external_zero"):
            return True
        if path.endswith("apply_external_partial_sell_fills"):
            return {"applied": True}
        return None

    async def run_audit(self, balance, history=None):
        with patch.object(lifecycle, "get_wallet_token_balance", AsyncMock(side_effect=balance)), \
             patch.object(lifecycle, "fetch_wallet_signatures_since_with_status",
                          AsyncMock(return_value=history or {"complete": False, "signatures": []})):
            return await lifecycle.reconcile_external_partial_sell_fills(self.request)

    async def test_zero_balance_quarantines_without_inventing_sale(self):
        result = await self.run_audit([self.balance, self.balance])
        self.assertEqual(result["pending"], 1)
        self.assertEqual(result["applied"], 0)
        self.assertTrue(any(p.endswith("quarantine_external_zero") for p, _ in self.calls))
        self.assertTrue(any(p.endswith("balance_check_touch") for p, _ in self.calls))
        self.assertFalse(any(p.endswith("apply_external_partial_sell_fills") for p, _ in self.calls))

    async def test_inconsistent_second_read_keeps_slot(self):
        changed = {"rawAmount": "1", "decimals": 6, "amount": "0.000001"}
        result = await self.run_audit([self.balance, changed])
        self.assertEqual(result["pending"], 1)
        self.assertFalse(any(p.endswith("quarantine_external_zero") for p, _ in self.calls))

    async def test_canonical_lower_bound_never_quarantines(self):
        result = await self.run_audit([dict(self.balance, balanceScope="canonical_positive_lower_bound")])
        self.assertEqual(result["pending"], 1)
        self.assertFalse(any(p.endswith("quarantine_external_zero") for p, _ in self.calls))

    async def test_verified_full_external_sale_quarantines_then_applies_cash(self):
        block_time = int(datetime(2026, 12, 31, 10, 1, tzinfo=timezone.utc).timestamp())
        self.candidate["events"] = [{"signature": "signature", "token_amount": "10",
                                     "event_at": "2026-12-31T10:01:00+00:00"}]
        tx = {"meta": {"err": None}, "slot": 101, "blockTime": block_time}
        with patch.object(lifecycle, "get_wallet_token_balance", AsyncMock(return_value=self.balance)), \
             patch.object(lifecycle, "classify_signature_status", return_value="confirmed"), \
             patch.object(lifecycle, "extract_live_fill", return_value={
                 "tokenAmount": "10", "solAmount": "0.001", "feeSol": "0.000005"}):
            result = await lifecycle.reconcile_external_partial_sell_fills(
                self.request, signature_status_fetcher=AsyncMock(return_value={}),
                transaction_fetcher=AsyncMock(return_value=tx))
        self.assertEqual(result["applied"], 1)
        calls = [payload for path, payload in self.calls if path.endswith("apply_external_partial_sell_fills")]
        self.assertEqual(calls[0]["p_verified_wallet_balance"], "0.000000")
        self.assertEqual(calls[0]["p_fills"][0]["sol_amount"], "0.001")

    async def test_confirmed_and_unknown_orders_not_waiting_for_external_history(self):
        # A timed-out external lookup must not suppress the separate linked sweep.
        async def slow(*args, **kwargs):
            raise __import__("asyncio").TimeoutError
        linked = AsyncMock(return_value={"checked": 1, "applied": 0, "pending": 1, "errors": 0})
        with patch.object(lifecycle, "reconcile_external_partial_sell_fills", slow), \
             patch.object(lifecycle, "reconcile_external_failed_sell_fills", linked):
            result = await lifecycle._external_wallet_reconciliation_sweep(self.request)
        self.assertEqual(result["errors"], 1)
        linked.assert_awaited_once()

    async def test_owner_index_failure_uses_confirmed_transaction_fallback(self):
        fail=AsyncMock(side_effect=lifecycle.LiveExecutionError("solana_rpc_request_inconclusive"))
        reconcile=AsyncMock(return_value=True)
        with patch.object(lifecycle,"get_wallet_token_balance",fail), \
             patch.object(lifecycle,"_reconcile_full_external_sell_without_owner_index",reconcile):
            result=await lifecycle.reconcile_external_partial_sell_fills(self.request)
        self.assertEqual(result["applied"],1)
        reconcile.assert_awaited_once()
        self.assertFalse(any(p.endswith("quarantine_external_zero") for p,_ in self.calls))

    async def test_no_confirmed_evidence_keeps_position(self):
        fail=AsyncMock(side_effect=lifecycle.LiveExecutionError("solana_rpc_request_inconclusive"))
        with patch.object(lifecycle,"get_wallet_token_balance",fail), \
             patch.object(lifecycle,"_reconcile_full_external_sell_without_owner_index",AsyncMock(return_value=False)):
            result=await lifecycle.reconcile_external_partial_sell_fills(self.request)
        self.assertEqual(result["pending"],1)
        self.assertFalse(any(p.endswith("quarantine_external_zero") for p,_ in self.calls))

    async def test_confirmed_ata_full_sale_requires_exact_token_delta_and_cash(self):
        from solders.pubkey import Pubkey
        import sniper_execution as execution
        owner,mint=str(Pubkey.new_unique()),str(Pubkey.new_unique())
        program=execution.SPL_TOKEN_PROGRAM_ID
        ata=str(Pubkey.find_program_address(
            [bytes(Pubkey.from_string(owner)),bytes(Pubkey.from_string(program)),bytes(Pubkey.from_string(mint))],
            Pubkey.from_string("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"))[0])
        candidate=dict(self.candidate,public_key=owner,mint=mint)
        opened=datetime(2026,12,31,10,0,tzinfo=timezone.utc)
        ts=int(datetime(2026,12,31,10,1,tzinfo=timezone.utc).timestamp())
        def token(raw):
            return {"owner":owner,"mint":mint,"accountIndex":1,"uiTokenAmount":{"amount":raw,"decimals":6}}
        tx={"slot":12,"blockTime":ts,"transaction":{"message":{
            "accountKeys":[owner,ata],"header":{"numRequiredSignatures":1}}},
            "meta":{"err":None,"preTokenBalances":[token("10000000")],
                    "postTokenBalances":[token("0")],"postBalances":[1,0]}}
        async def request(method,path,*,payload):
            self.calls.append((path,payload))
            return {"applied":True}
        with patch.object(execution,"_solana_rpc_call",AsyncMock(return_value={"value":{"owner":program}})), \
             patch.object(lifecycle,"fetch_wallet_signatures_since_with_status",AsyncMock(return_value={
                 "complete":True,"signatures":[{"signature":"tx","blockTime":ts,"err":None}]})), \
             patch.object(lifecycle,"classify_signature_status",return_value="confirmed"), \
             patch.object(lifecycle,"extract_live_fill",return_value={"tokenAmount":"10","solAmount":"0.001","feeSol":"0.000005"}):
            from decimal import Decimal
            result=await lifecycle._reconcile_full_external_sell_without_owner_index(
                request,candidate,expected=Decimal("10"),opened_at=opened,
                signature_status_fetcher=AsyncMock(return_value={}),transaction_fetcher=AsyncMock(return_value=tx))
            self.assertTrue(result)
            tx["meta"]["postTokenBalances"]=[token("1")]
            result=await lifecycle._reconcile_full_external_sell_without_owner_index(
                request,candidate,expected=Decimal("10"),opened_at=opened,
                signature_status_fetcher=AsyncMock(return_value={}),transaction_fetcher=AsyncMock(return_value=tx))
            self.assertFalse(result)
        self.assertEqual(len(self.calls),1)
        self.assertTrue(self.calls[0][0].endswith("external_full_sale_evidence"))

    async def test_historical_repair_is_bounded_and_never_reopens_position(self):
        rows=[dict(self.candidate,closed_at="2026-12-31T10:02:00+00:00"),
              dict(self.candidate,position_id="other",closed_at="2026-12-31T10:03:00+00:00")]
        async def request(method,path,*,payload):
            self.calls.append((path,payload))
            if path.endswith("historical_external_sale_candidates"):
                return rows
        proof=AsyncMock(return_value=True)
        with patch.object(lifecycle,"_reconcile_full_external_sell_without_owner_index",proof):
            result=await lifecycle.reconcile_historical_external_zero_sales(request)
        self.assertEqual(result["checked"],1)
        self.assertEqual(result["applied"],1)
        self.assertEqual(proof.call_args.kwargs["historical_closed_at"].minute,2)
        self.assertTrue(any(path.endswith("historical_external_sale_touch") for path,_ in self.calls))
        self.assertFalse(any(path.endswith("quarantine_external_zero") for path,_ in self.calls))
