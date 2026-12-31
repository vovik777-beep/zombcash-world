from datetime import datetime, timezone
from decimal import Decimal
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch


WALLET_ID = "eb0961d8-a53f-479d-b732-c514bec369a0"
WALLET = "2W8h4sKW7CXc3E3ErfQmjMJD2G8Jxzfe9ZmtXqqQgDuA"
POSITION_ID = "f1dcb7b1-bad6-4f20-a6bb-47df4f8b4ef4"
MINT = "9mkgC9KuE3ygkU1yEDVAXMo8tyvf8pHfkpibbtW7xaXw"
OPENED_AT = "2026-12-31T19:12:40+00:00"

EVENTS = [
    {
        "signature": "7H8ysFcTJQYnSgXxiy1aSczPoQ7sAeuHbGFfLSNLRCp5cJBUDDcH4ovq6g8J13Pq5DkpEy9odk8xwyj1ztszdDR",
        "token_amount": "10079.002065",
        "event_at": "2026-12-31T19:12:48+00:00",
        "sol": "0.000921151",
    },
    {
        "signature": "3DvSHTi3G9yxV7qsb7xXApitsJsTdBPvwhBxSk8wsuqQUua6o8fgQaZNPFVi4468pDJtcT3ekcNRMqDLxRg5QKSV",
        "token_amount": "5039.501032",
        "event_at": "2026-12-31T19:12:55+00:00",
        "sol": "0.000460560",
    },
    {
        "signature": "3bc49BJ6hQqSSxLzCZvVQRXe6pGJUhPpbMGAehEr57Y5BwPyWpsVu85XjfujCq1HehJF9azF4epaVwaKeT5Xq8dC",
        "token_amount": "157.735228",
        "event_at": "2026-12-31T19:13:24+00:00",
        "sol": "0.000014415",
    },
]


class SniperLiveExternalPartialSellReconciliationTests(IsolatedAsyncioTestCase):
    async def test_reconciles_multiple_partial_external_sells_against_exact_wallet_delta(self):
        from sniper_live_lifecycle import reconcile_external_partial_sell_fills

        expected = Decimal("22560.651764")
        wallet_balance = Decimal("7284.413439")
        calls = []
        by_signature = {event["signature"]: event for event in EVENTS}

        async def request(method, path, payload=None):
            payload = payload or {}
            calls.append((path, payload))
            if path == "rpc/sniper_live_external_sell_balance_mismatch_candidates":
                return [{
                    "position_id": POSITION_ID,
                    "telegram_id": 123456789,
                    "wallet_id": WALLET_ID,
                    "mint": MINT,
                    "public_key": WALLET,
                    "expected_quantity": str(expected),
                    "opened_at": OPENED_AT,
                    "events": [
                        {key: event[key] for key in ("signature", "token_amount", "event_at")}
                        for event in EVENTS
                    ],
                    "known_order_signatures": [
                        "51GUso4R5NP9874oFXa8mhAG7g14oaHw1RJpaidW5qZK3nqkntbqMRqHh79nNfLtNESnRP2ddZeYW794p8eYHDeh",
                        "L7eLLV1gmyyzAGhAcRAFY5PZvh5qf4AWcZQJisiMtaodhZyRpH3PhoUphQXh4qDy6s8CieerD76Aio9vFJr95jC",
                    ],
                    "reconciled_signatures": [],
                }]
            if path == "rpc/sniper_live_position_apply_external_partial_sell_fills":
                return {
                    "applied": True,
                    "status": "open",
                    "remainingQuantity": str(wallet_balance),
                    "fillCount": 3,
                }
            raise AssertionError(path)

        async def status_fetcher(signature):
            return {"confirmationStatus": "finalized", "err": None}

        async def transaction_fetcher(signature):
            event = by_signature[signature]
            return {
                "meta": {"err": None},
                "slot": 488305900 + EVENTS.index(event),
                "blockTime": int(datetime.fromisoformat(event["event_at"]).timestamp()),
            }

        def fill_parser(transaction, *, wallet_public_key, mint, side, creation_slot=None):
            self.assertEqual(wallet_public_key, WALLET)
            self.assertEqual(mint, MINT)
            self.assertEqual(side, "sell")
            event = EVENTS[transaction["slot"] - 488305900]
            return {
                "tokenAmount": event["token_amount"],
                "solAmount": event["sol"],
                "feeSol": "0.000005",
                "quoteMint": None,
            }

        with (
            patch("sniper_live_lifecycle.extract_live_fill", side_effect=fill_parser),
            patch(
                "sniper_live_lifecycle.get_wallet_token_balance",
                new=AsyncMock(return_value={"rawAmount": "7284413439", "decimals": 6}),
            ),
        ):
            result = await reconcile_external_partial_sell_fills(
                request,
                signature_status_fetcher=status_fetcher,
                transaction_fetcher=transaction_fetcher,
                limit=3,
            )

        self.assertEqual(result, {"checked": 1, "applied": 1, "pending": 0, "errors": 0})
        apply_payloads = [
            payload for path, payload in calls
            if path == "rpc/sniper_live_position_apply_external_partial_sell_fills"
        ]
        self.assertEqual(len(apply_payloads), 1)
        payload = apply_payloads[0]
        self.assertEqual(payload["p_position_id"], POSITION_ID)
        self.assertEqual(payload["p_expected_quantity"], str(expected))
        self.assertEqual(payload["p_verified_wallet_balance"], str(wallet_balance))
        self.assertEqual(len(payload["p_fills"]), 3)
        self.assertEqual(
            sum(Decimal(fill["token_amount"]) for fill in payload["p_fills"]),
            expected - wallet_balance,
        )

    async def test_does_not_apply_when_external_events_do_not_explain_balance_delta(self):
        from sniper_live_lifecycle import reconcile_external_partial_sell_fills

        calls = []

        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_external_sell_balance_mismatch_candidates":
                return [{
                    "position_id": POSITION_ID,
                    "telegram_id": 123456789,
                    "wallet_id": WALLET_ID,
                    "mint": MINT,
                    "public_key": WALLET,
                    "expected_quantity": "22560.651764",
                    "opened_at": OPENED_AT,
                    "events": [{
                        "signature": EVENTS[0]["signature"],
                        "token_amount": EVENTS[0]["token_amount"],
                        "event_at": EVENTS[0]["event_at"],
                    }],
                    "known_order_signatures": [],
                    "reconciled_signatures": [],
                }]
            raise AssertionError(path)

        with (
            patch(
                "sniper_live_lifecycle.get_wallet_token_balance",
                new=AsyncMock(return_value={"rawAmount": "7284413439", "decimals": 6}),
            ),
            patch(
                "sniper_live_lifecycle.fetch_wallet_signatures_since_with_status",
                new=AsyncMock(return_value={"signatures": [], "complete": False}),
            ),
        ):
            result = await reconcile_external_partial_sell_fills(request, limit=1)

        self.assertEqual(result, {"checked": 1, "applied": 0, "pending": 1, "errors": 0})
        self.assertFalse(any(
            path == "rpc/sniper_live_position_apply_external_partial_sell_fills"
            for path, _ in calls
        ))

    async def test_does_not_apply_unconfirmed_external_sell_transaction(self):
        from sniper_live_lifecycle import reconcile_external_partial_sell_fills

        calls = []

        async def request(method, path, payload=None):
            calls.append((path, payload or {}))
            if path == "rpc/sniper_live_external_sell_balance_mismatch_candidates":
                return [{
                    "position_id": POSITION_ID,
                    "telegram_id": 123456789,
                    "wallet_id": WALLET_ID,
                    "mint": MINT,
                    "public_key": WALLET,
                    "expected_quantity": "10079.002065",
                    "opened_at": OPENED_AT,
                    "events": [{
                        "signature": EVENTS[0]["signature"],
                        "token_amount": EVENTS[0]["token_amount"],
                        "event_at": EVENTS[0]["event_at"],
                    }],
                    "known_order_signatures": [],
                    "reconciled_signatures": [],
                }]
            raise AssertionError(path)

        async def status_fetcher(signature):
            return {"confirmationStatus": "processed", "err": None}

        with (
            patch(
                "sniper_live_lifecycle.get_wallet_token_balance",
                new=AsyncMock(return_value={"rawAmount": "0", "decimals": 6}),
            ),
            patch("sniper_live_lifecycle.extract_live_fill") as fill_parser,
        ):
            result = await reconcile_external_partial_sell_fills(
                request, signature_status_fetcher=status_fetcher,
                transaction_fetcher=AsyncMock(), limit=1,
            )

        self.assertEqual(result, {"checked": 1, "applied": 0, "pending": 1, "errors": 0})
        fill_parser.assert_not_called()
        self.assertFalse(any(
            path == "rpc/sniper_live_position_apply_external_partial_sell_fills"
            for path, _ in calls
        ))


if __name__ == "__main__":
    import unittest
    unittest.main()
