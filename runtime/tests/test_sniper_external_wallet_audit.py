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
