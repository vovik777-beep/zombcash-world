from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch


WALLET_ID = "eb0961d8-a53f-479d-b732-c514bec369a0"
WALLET = "2W8h4sKW7CXc3E3ErfQmjMJD2G8Jxzfe9ZmtXqqQgDuA"

CASES = [
    {
        "position_id": "b6d18530-3280-4397-b4cf-09c34b2eac80",
        "failed_order_id": "3c94fca4-6629-404b-bdf9-c88e8be4d5ec",
        "failed_signature": "2oMP9VEkUZkK5LKUGMWGopPn3itK5BA5gg1rrirZSzjzv5konmUWn3B8URJk4Drvviz7V2dFTH5B5U4BPngYhqwy",
        "mint": "7XvbDf8SEJZdWg9tJoYazYavtESqj3zyTgk7Qycpump",
        "signature": "4qBVmeVqexU6z6hxqq3orGnRek7rN4iHeCgSAaKBnXEWo6w7bVXD4nMKkNjSGsL4u7EvnGifmddLKK4oz16mXs9b",
        "amount": "68574.403525",
        "sol": "0.0037073",
        "failed_at": "2026-12-28T23:35:20+00:00",
        "event_at": "2026-12-28T23:35:21+00:00",
        "block_time": 1798500921,
        "slot": 487181060,
    },
    {
        "position_id": "becafdee-1865-4ddb-9895-8174f0a88561",
        "failed_order_id": "3a537cd8-8491-4eee-8688-81cf724559a9",
        "failed_signature": "MQN1vyRBT4nwxRRbzzme91E1FGsTTXWnUYwH9C8YGjpPnERmTPYBDpCWUu1fpDNG4Q2k6zxbcUrAXoLzBCgdMKs",
        "mint": "HenjViaZNZf76du5Ti3SaphKrj87j55TK39iXiVQqZwz",
        "signature": "5dKrvc9aWVYjpF7jTKYUiW7JurjTadCmnTyBGkbTTg1XwXtBgvsSHFixh22dELPS92J3tHqsbRY94RtgYE13iRW",
        "amount": "84955.415014",
        "sol": "0.003559724",
        "failed_at": "2026-12-28T23:51:36+00:00",
        "event_at": "2026-12-28T23:51:37+00:00",
        "block_time": 1798501897,
        "slot": 487185563,
    },
    {
        "position_id": "de3af337-ddbe-4333-a0db-56ef458010b5",
        "failed_order_id": "11209711-2e45-49e8-b6e3-dfb7170f0d44",
        "failed_signature": "58JJP4JdLDHbvAeLc5Q7MUmYpDXX4REEP2no9jRmpsXmVz12qwvR53ANB3xHfBf5meqWZHuRedqbGp4uy2m6LNv5",
        "mint": "FgBMqU5LAftQtih1W4FwHLJKuQFRgR8uFk6vaCzwpump",
        "signature": "5Zq8jVFAjFWWvj7kfWAJ6WJbgHp1CkVxrD7z6mniijg31TS4TgUe6QM695Gb5L8grkacMmBkZ157bvA3taAted",
        "amount": "11190.303953",
        "sol": "0.003354734",
        "failed_at": "2026-12-29T00:02:25+00:00",
        "event_at": "2026-12-29T00:02:26+00:00",
        "block_time": 1798502546,
        "slot": 487188571,
    },
    {
        "position_id": "4e9056ed-6a4a-4df0-840d-3e590fd17feb",
        "failed_order_id": "5dc454f2-ab2b-497d-a708-e8164b97afe6",
        "failed_signature": "2NDxWDYJSEk4CKT7UA7qh2yMskZy9M91ATkzZXHeNM5hbHNrry4wE5aspdDE7r5k7TZy9hvb8KmEsvU9a8LzGLQT",
        "mint": "3PmHqRt4trxaW43C9ZWsayu2ceBdtdtDBpLhaeofpump",
        "signature": "5gdqjYxvBey2GomEccxU4MezrVZV8MzesvZrr3QexJGijkz733oa4MDo4mZMdXUFXmo6KVqi93YKAVomLxtYEACf",
        "amount": "21048.608207",
        "sol": "0.004149415",
        "failed_at": "2026-12-29T00:31:08+00:00",
        "event_at": "2026-12-29T00:31:09+00:00",
        "block_time": 1798504269,
        "slot": 487196544,
    },
]


class SniperLiveExternalSellFillReconciliationTests(IsolatedAsyncioTestCase):
    async def test_reconciles_the_three_observed_production_cases(self):
        from sniper_live_lifecycle import reconcile_external_failed_sell_fills

        calls = []
        by_signature = {case["signature"]: case for case in CASES}

        async def request(method, path, payload=None):
            payload = payload or {}
            calls.append((path, payload))
            if path == "rpc/sniper_live_external_failed_sell_candidates":
                return [
                    {
                        "failed_order_id": case["failed_order_id"],
                        "failed_order_signature": case["failed_signature"],
                        "failed_order_created_at": case["failed_at"],
                        "position_id": case["position_id"],
                        "telegram_id": 123456789,
                        "wallet_id": WALLET_ID,
                        "mint": case["mint"],
                        "expected_quantity": case["amount"],
                        "signature": case["signature"],
                        "event_token_amount": case["amount"],
                        "event_at": case["event_at"],
                    }
                    for case in CASES
                ]
            if path == "rpc/sniper_live_order_wallet_get":
                case = next(c for c in CASES if c["failed_order_id"] == payload["p_order_id"])
                return {
                    "walletId": WALLET_ID, "publicKey": WALLET,
                    "orderStatus": "failed", "signature": case["failed_signature"],
                }
            if path == "rpc/sniper_live_position_apply_external_sell_fill":
                return {"applied": True, "status": "closed"}
            raise AssertionError(path)

        async def status_fetcher(signature):
            if any(signature == case["failed_signature"] for case in CASES):
                return {"confirmationStatus": "finalized", "err": {"InstructionError": [0, 1]}}
            if signature in by_signature:
                return {"confirmationStatus": "finalized", "err": None}
            return None

        async def transaction_fetcher(signature):
            case = by_signature[signature]
            return {
                "_signature": signature, "meta": {"err": None},
                "slot": case["slot"], "blockTime": case["block_time"],
            }

        def fill_parser(transaction, *, wallet_public_key, mint, side, creation_slot=None):
            case = by_signature[transaction["_signature"]]
            self.assertEqual(wallet_public_key, WALLET)
            self.assertEqual(mint, case["mint"])
            self.assertEqual(side, "sell")
            return {
                "tokenAmount": case["amount"], "solAmount": case["sol"],
                "feeSol": "0.000005", "quoteMint": None,
                "slot": case["slot"], "blockTime": case["block_time"],
            }

        with (
            patch("sniper_live_lifecycle.extract_live_fill", side_effect=fill_parser),
            patch(
                "sniper_live_lifecycle.get_wallet_token_balance",
                new=AsyncMock(return_value={"rawAmount": "0", "decimals": 6}),
            ),
        ):
            result = await reconcile_external_failed_sell_fills(
                request, signature_status_fetcher=status_fetcher,
                transaction_fetcher=transaction_fetcher, limit=10,
            )

        self.assertEqual(result, {"checked": 4, "applied": 4, "pending": 0, "errors": 0})
        applied_payloads = [
            payload for path, payload in calls
            if path == "rpc/sniper_live_position_apply_external_sell_fill"
        ]
        self.assertEqual(len(applied_payloads), 4)
        self.assertEqual(
            {payload["p_signature"] for payload in applied_payloads},
            {case["signature"] for case in CASES},
        )
        self.assertEqual(
            {payload["p_token_amount"] for payload in applied_payloads},
            {case["amount"] for case in CASES},
        )
        self.assertEqual(
            {payload["p_sol_amount"] for payload in applied_payloads},
            {case["sol"] for case in CASES},
        )


    async def test_does_not_apply_if_wallet_still_holds_tokens(self):
        from sniper_live_lifecycle import reconcile_external_failed_sell_fills

        case = CASES[0]
        calls = []

        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_external_failed_sell_candidates":
                return [{
                    "failed_order_id": case["failed_order_id"],
                    "failed_order_signature": case["failed_signature"],
                    "failed_order_created_at": case["failed_at"],
                    "position_id": case["position_id"],
                    "telegram_id": 123456789,
                    "wallet_id": WALLET_ID,
                    "mint": case["mint"],
                    "expected_quantity": case["amount"],
                    "signature": case["signature"],
                    "event_token_amount": case["amount"],
                    "event_at": case["event_at"],
                }]
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "walletId": WALLET_ID, "publicKey": WALLET,
                    "orderStatus": "failed", "signature": case["failed_signature"],
                }
            raise AssertionError(path)

        async def status_fetcher(signature):
            return {
                "confirmationStatus": "finalized",
                "err": {"InstructionError": [0, 1]} if signature == case["failed_signature"] else None,
            }

        async def transaction_fetcher(signature):
            return {"meta": {"err": None}, "slot": case["slot"], "blockTime": case["block_time"]}

        def fill_parser(transaction, **kwargs):
            return {
                "tokenAmount": case["amount"], "solAmount": case["sol"],
                "feeSol": "0.000005", "quoteMint": None,
            }

        with (
            patch("sniper_live_lifecycle.extract_live_fill", side_effect=fill_parser),
            patch(
                "sniper_live_lifecycle.get_wallet_token_balance",
                new=AsyncMock(return_value={"rawAmount": "123", "decimals": 6}),
            ),
        ):
            result = await reconcile_external_failed_sell_fills(
                request, signature_status_fetcher=status_fetcher,
                transaction_fetcher=transaction_fetcher, limit=1,
            )

        self.assertEqual(result["applied"], 0)
        self.assertEqual(result["pending"], 1)
        self.assertFalse(any(path == "rpc/sniper_live_position_apply_external_sell_fill"
                             for path, _ in calls))


    async def test_missing_additive_rpc_does_not_raise_into_existing_worker(self):
        from sniper_live_lifecycle import reconcile_external_failed_sell_fills

        async def request(method, path, payload=None):
            raise RuntimeError("function_not_found")

        result = await reconcile_external_failed_sell_fills(request)
        self.assertEqual(result, {"checked": 0, "applied": 0, "pending": 0, "errors": 1})

    async def test_does_not_apply_if_external_transaction_is_not_confirmed(self):
        from sniper_live_lifecycle import reconcile_external_failed_sell_fills

        case = CASES[0]
        calls = []

        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_external_failed_sell_candidates":
                return [{
                    "failed_order_id": case["failed_order_id"],
                    "failed_order_signature": case["failed_signature"],
                    "failed_order_created_at": case["failed_at"],
                    "position_id": case["position_id"],
                    "telegram_id": 123456789,
                    "wallet_id": WALLET_ID,
                    "mint": case["mint"],
                    "expected_quantity": case["amount"],
                    "signature": case["signature"],
                    "event_token_amount": case["amount"],
                    "event_at": case["event_at"],
                }]
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "walletId": WALLET_ID, "publicKey": WALLET,
                    "orderStatus": "failed", "signature": case["failed_signature"],
                }
            raise AssertionError(path)

        async def status_fetcher(signature):
            if signature == case["failed_signature"]:
                return {"confirmationStatus": "finalized", "err": {"InstructionError": [0, 1]}}
            return {"confirmationStatus": "processed", "err": None}

        result = await reconcile_external_failed_sell_fills(
            request, signature_status_fetcher=status_fetcher,
            transaction_fetcher=AsyncMock(), limit=1,
        )
        self.assertEqual(result["applied"], 0)
        self.assertEqual(result["pending"], 1)
        self.assertFalse(any(path == "rpc/sniper_live_position_apply_external_sell_fill"
                             for path, _ in calls))

    async def test_chain_history_fallback_reconciles_a_rayidum_wsol_full_sell_without_feed_event(self):
        from sniper_live_lifecycle import reconcile_external_failed_sell_fills

        case = CASES[0]
        calls = []

        async def request(method, path, payload=None):
            payload = payload or {}
            calls.append((path, payload))
            if path == "rpc/sniper_live_external_failed_sell_candidates":
                return [{
                    "failed_order_id": case["failed_order_id"],
                    "failed_order_signature": case["failed_signature"],
                    "failed_order_created_at": case["failed_at"],
                    "position_id": case["position_id"],
                    "telegram_id": 123456789,
                    "wallet_id": WALLET_ID,
                    "mint": case["mint"],
                    "expected_quantity": case["amount"],
                    "signature": None,
                    "event_token_amount": None,
                    "event_at": None,
                }]
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "walletId": WALLET_ID, "publicKey": WALLET,
                    "orderStatus": "failed", "signature": case["failed_signature"],
                    "hasFill": False,
                }
            if path == "rpc/sniper_live_external_sell_trade_event_record":
                return {"recorded": True}
            if path == "rpc/sniper_live_position_apply_external_sell_fill":
                return {"applied": True, "status": "closed"}
            raise AssertionError(path)

        async def status_fetcher(signature):
            if signature == case["failed_signature"]:
                return {"confirmationStatus": "finalized", "err": {"InstructionError": [0, 1]}}
            if signature == case["signature"]:
                return {"confirmationStatus": "finalized", "err": None}
            return None

        async def transaction_fetcher(signature):
            return {
                "_signature": signature, "meta": {"err": None},
                "slot": case["slot"], "blockTime": case["block_time"],
            }

        def fill_parser(transaction, *, wallet_public_key, mint, side, creation_slot=None):
            self.assertEqual(wallet_public_key, WALLET)
            self.assertEqual(mint, case["mint"])
            self.assertEqual(side, "sell")
            return {
                "tokenAmount": case["amount"], "solAmount": "0.004858697",
                "feeSol": "0.000006", "quoteMint": None,
                "slot": case["slot"], "blockTime": case["block_time"],
            }

        with (
            patch("sniper_live_lifecycle.fetch_wallet_signatures_since_with_status",
                  new=AsyncMock(return_value={
                      "signatures": [{
                          "signature": case["signature"], "slot": case["slot"],
                          "blockTime": case["block_time"], "err": None,
                      }],
                      "complete": True,
                  })),
            patch("sniper_live_lifecycle.extract_live_fill", side_effect=fill_parser),
            patch(
                "sniper_live_lifecycle.get_wallet_token_balance",
                new=AsyncMock(return_value={"rawAmount": "0", "decimals": 6}),
            ),
        ):
            result = await reconcile_external_failed_sell_fills(
                request, signature_status_fetcher=status_fetcher,
                transaction_fetcher=transaction_fetcher, limit=1,
            )

        self.assertEqual(result, {"checked": 1, "applied": 1, "pending": 0, "errors": 0})
        record_payloads = [
            payload for path, payload in calls
            if path == "rpc/sniper_live_external_sell_trade_event_record"
        ]
        self.assertEqual(len(record_payloads), 1)
        self.assertEqual(record_payloads[0]["p_signature"], case["signature"])
        self.assertEqual(record_payloads[0]["p_token_amount"], case["amount"])
        self.assertEqual(record_payloads[0]["p_sol_amount"], "0.004858697")
        apply_payloads = [
            payload for path, payload in calls
            if path == "rpc/sniper_live_position_apply_external_sell_fill"
        ]
        self.assertEqual(len(apply_payloads), 1)
        self.assertEqual(apply_payloads[0]["p_fee_sol"], "0.000006")

    async def test_chain_history_fallback_fails_closed_when_history_scan_is_incomplete(self):
        from sniper_live_lifecycle import reconcile_external_failed_sell_fills

        case = CASES[0]
        calls = []

        async def request(method, path, payload=None):
            payload = payload or {}
            calls.append((path, payload))
            if path == "rpc/sniper_live_external_failed_sell_candidates":
                return [{
                    "failed_order_id": case["failed_order_id"],
                    "failed_order_signature": case["failed_signature"],
                    "failed_order_created_at": case["failed_at"],
                    "position_id": case["position_id"],
                    "telegram_id": 123456789,
                    "wallet_id": WALLET_ID,
                    "mint": case["mint"],
                    "expected_quantity": case["amount"],
                    "signature": None,
                    "event_token_amount": None,
                    "event_at": None,
                }]
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "walletId": WALLET_ID, "publicKey": WALLET,
                    "orderStatus": "failed", "signature": case["failed_signature"],
                    "hasFill": False,
                }
            raise AssertionError(path)

        async def status_fetcher(signature):
            return {"confirmationStatus": "finalized", "err": {"InstructionError": [0, 1]}}

        with patch(
            "sniper_live_lifecycle.fetch_wallet_signatures_since_with_status",
            new=AsyncMock(return_value={"signatures": [], "complete": False}),
        ):
            result = await reconcile_external_failed_sell_fills(
                request, signature_status_fetcher=status_fetcher,
                transaction_fetcher=AsyncMock(), limit=1,
            )

        self.assertEqual(result, {"checked": 1, "applied": 0, "pending": 1, "errors": 0})
        self.assertFalse(any(
            path in {
                "rpc/sniper_live_external_sell_trade_event_record",
                "rpc/sniper_live_position_apply_external_sell_fill",
            }
            for path, _ in calls
        ))

    async def test_does_not_accept_a_feed_amount_that_differs_from_chain_fill(self):
        from sniper_live_lifecycle import reconcile_external_failed_sell_fills

        case = CASES[0]
        calls = []

        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_external_failed_sell_candidates":
                return [{
                    "failed_order_id": case["failed_order_id"],
                    "failed_order_signature": case["failed_signature"],
                    "failed_order_created_at": case["failed_at"],
                    "position_id": case["position_id"],
                    "telegram_id": 123456789,
                    "wallet_id": WALLET_ID,
                    "mint": case["mint"],
                    "expected_quantity": case["amount"],
                    "signature": case["signature"],
                    "event_token_amount": case["amount"],
                    "event_at": case["event_at"],
                }]
            if path == "rpc/sniper_live_order_wallet_get":
                return {
                    "walletId": WALLET_ID, "publicKey": WALLET,
                    "orderStatus": "failed", "signature": case["failed_signature"],
                }
            raise AssertionError(path)

        async def status_fetcher(signature):
            return {
                "confirmationStatus": "finalized",
                "err": {"InstructionError": [0, 1]} if signature == case["failed_signature"] else None,
            }

        async def transaction_fetcher(signature):
            return {"_signature": signature, "meta": {"err": None},
                    "slot": case["slot"], "blockTime": case["block_time"]}

        def fill_parser(transaction, **kwargs):
            return {
                "tokenAmount": "1", "solAmount": case["sol"],
                "feeSol": "0.000005", "quoteMint": None,
            }

        with patch("sniper_live_lifecycle.extract_live_fill", side_effect=fill_parser):
            result = await reconcile_external_failed_sell_fills(
                request, signature_status_fetcher=status_fetcher,
                transaction_fetcher=transaction_fetcher, limit=1,
            )

        self.assertEqual(result["applied"], 0)
        self.assertEqual(result["pending"], 1)
        self.assertFalse(any(path == "rpc/sniper_live_position_apply_external_sell_fill"
                             for path, _ in calls))
