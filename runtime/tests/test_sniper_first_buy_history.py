import unittest
from unittest.mock import AsyncMock, patch

import sniper_first_buy_history as history


MINT = "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump"
CREATOR = "B" * 32
BUYER = "C" * 32


class FirstBuyHistoryTests(unittest.IsolatedAsyncioTestCase):
    def _launch(self):
        return {
            "mint": MINT,
            "creator": CREATOR,
            "signature": "launch-signature",
            "eventIndex": 0,
        }

    def _block(self, signature, block_time, tx_index, logs=None):
        rows = [
            {"transaction": {"signatures": [f"other-{index}"],
                            "message": {"accountKeys": [f"other-key-{index}"]}},
             "meta": {"err": None, "logMessages": []}}
            for index in range(tx_index)
        ]
        rows.append({
            "transaction": {"signatures": [signature],
                            "message": {"accountKeys": [MINT]}},
            "meta": {"err": None, "logMessages": logs or []},
        })
        return {"blockTime": block_time, "transactions": rows}

    async def test_complete_history_returns_earliest_target_wallet_buy(self):
        signatures = [
            {"signature": "target-signature", "slot": 102, "err": None},
            {"signature": "earlier-signature", "slot": 101, "err": None},
            {"signature": "launch-signature", "slot": 100, "err": None},
        ]
        blocks = {
            100: self._block("launch-signature", 1_800_000_000, 0),
            101: self._block("earlier-signature", 1_800_000_001, 2, ["earlier"]),
            102: self._block("target-signature", 1_800_000_002, 3, ["target"]),
        }
        async def rpc(_session, _url, method, params, _request_id, _headers):
            if method == "getSignaturesForAddress":
                return signatures
            return blocks[params[0]]
        normalized = {
            "mint": MINT, "signature": "earlier-signature", "eventIndex": 0,
            "side": "buy", "trader": BUYER, "solAmount": 0.3,
            "tokenAmount": 10, "priceSol": 0.03,
        }
        def decode(logs):
            return [{
                "mint": MINT, "is_buy": True, "user": BUYER,
                "quote_mint": "So11111111111111111111111111111111111111112",
                "sol_amount": 300_000_000, "token_amount": 10_000_000,
            }] if logs else []
        with patch.object(history, "_rpc_endpoint", return_value=("https://rpc.invalid", "helius", {})), \
             patch.object(history, "_rpc", side_effect=rpc), \
             patch.object(history, "extract_trade_events", side_effect=decode), \
             patch.object(history, "_normalize_pumpfun_log_trade", side_effect=lambda event, mint, signature, event_index: {**normalized, "signature": signature, "eventIndex": event_index}), \
             patch.object(history.asyncio, "sleep", new=AsyncMock()):
            result = await history.verify_first_buy_history(
                self._launch(), object(), through_signature="target-signature",
                target_trader=BUYER, state={},
            )
        self.assertTrue(result["complete"])
        self.assertEqual(result["events"][0]["signature"], "earlier-signature")
        self.assertEqual(result["events"][0]["slot"], 101)
        self.assertEqual(result["events"][0]["transactionIndex"], 2)
        self.assertTrue(result["events"][0]["coverageComplete"])
        self.assertEqual(result["launch_order"]["slot"], 100)

    async def test_missing_launch_signature_fails_closed(self):
        with patch.object(history, "_rpc_endpoint", return_value=("https://rpc.invalid", "helius", {})), \
             patch.object(history, "_rpc", new=AsyncMock(return_value=[
                 {"signature": "target-signature", "slot": 102, "err": None},
             ])):
            result = await history.verify_first_buy_history(
                self._launch(), object(), through_signature="target-signature",
                target_trader=BUYER, state={},
            )
        self.assertFalse(result["complete"])
        self.assertEqual(result["reason"], "RuntimeError")
        self.assertEqual(result["requests"], 1)

    async def test_more_than_eight_slots_fails_before_block_fetch(self):
        signatures = [{"signature": f"trade-{i}", "slot": 200 - i, "err": None}
                      for i in range(9)]
        signatures.append({"signature": "launch-signature", "slot": 100, "err": None})
        request = AsyncMock(return_value=signatures)
        with patch.object(history, "_rpc_endpoint", return_value=("https://rpc.invalid", "helius", {})), \
             patch.object(history, "_rpc", request):
            result = await history.verify_first_buy_history(
                self._launch(), object(), through_signature="trade-0",
                target_trader=BUYER, state={},
            )
        self.assertFalse(result["complete"])
        self.assertEqual(result["requests"], 1)
        request.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
