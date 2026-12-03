import asyncio
import unittest

from sniper_wallet_reconciliation import (
    ReconciliationIncomplete,
    scan_wallet_history,
    wallet_transaction_delta,
)


WALLET = "Wallet111111111111111111111111111111111"


def tx(pre, post, *, failed=False, fee=5000, keys=None):
    return {
        "transaction": {"message": {"accountKeys": keys or [WALLET, "Other111111111111111111111111111111111"]}},
        "meta": {
            "preBalances": pre,
            "postBalances": post,
            "fee": fee,
            "err": {"InstructionError": [0, "Custom"]} if failed else None,
        },
    }


class WalletTransactionDeltaTests(unittest.TestCase):
    def test_failed_transaction_keeps_real_fee_balance_delta(self):
        item = wallet_transaction_delta(
            tx([100000, 0], [95000, 0], failed=True),
            WALLET,
            "failed-signature",
            101,
        )
        self.assertEqual(item.delta_lamports, -5000)
        self.assertEqual(item.fee_lamports, 5000)
        self.assertTrue(item.failed)

    def test_loaded_addresses_are_resolved_after_static_keys(self):
        transaction = tx([10, 20], [10, 15], keys=["Other111111111111111111111111111111111"])
        transaction["meta"]["loadedAddresses"] = {
            "writable": [WALLET],
            "readonly": [],
        }
        item = wallet_transaction_delta(transaction, WALLET, "sig", 10)
        self.assertEqual(item.delta_lamports, -5)

    def test_missing_balance_metadata_fails_closed(self):
        transaction = tx([10], [10])
        transaction["meta"]["postBalances"] = None
        with self.assertRaisesRegex(ReconciliationIncomplete, "transaction_balance_metadata_incomplete"):
            wallet_transaction_delta(transaction, WALLET, "sig", 10)


class WalletHistoryScanTests(unittest.TestCase):
    def test_scans_every_page_to_baseline_and_matches_balance(self):
        async def run():
            calls = []
            async def rpc(method, params):
                calls.append((method, params))
                if method == "getBalance":
                    return {"context": {"slot": 120}, "value": 95000}
                if method == "getSignaturesForAddress":
                    before = params[1].get("before")
                    if before is None:
                        return [
                            {"signature": "sig-new", "slot": 110},
                            {"signature": "sig-old", "slot": 100},
                        ]
                    raise AssertionError("baseline boundary should stop pagination")
                if method == "getTransaction":
                    return tx([100000, 0], [95000, 0], failed=True)
                raise AssertionError(method)

            result = await scan_wallet_history(
                rpc=rpc, public_key=WALLET, baseline_slot=100,
                baseline_lamports=100000, archival_history_guaranteed=True,
                page_size=2,
            )
            self.assertEqual(result.calculated_lamports, 95000)
            self.assertEqual(result.observed_lamports, 95000)
            self.assertEqual(result.transaction_count, 1)
            self.assertEqual(result.discrepancy_lamports, 0)
            self.assertEqual([call[0] for call in calls], [
                "getBalance", "getSignaturesForAddress", "getTransaction"
            ])
        asyncio.run(run())

    def test_non_archival_provider_is_rejected_before_rpc(self):
        async def run():
            async def rpc(method, params):
                raise AssertionError("RPC must not be called")
            with self.assertRaisesRegex(ReconciliationIncomplete, "archival_history_provider_required"):
                await scan_wallet_history(
                    rpc=rpc, public_key=WALLET, baseline_slot=1,
                    baseline_lamports=10, archival_history_guaranteed=False,
                )
        asyncio.run(run())

    def test_unavailable_transaction_detail_never_completes(self):
        async def run():
            async def rpc(method, params):
                if method == "getBalance":
                    return {"context": {"slot": 120}, "value": 10}
                if method == "getSignaturesForAddress":
                    return [{"signature": "sig-new", "slot": 110}, {"signature": "sig-old", "slot": 100}]
                if method == "getTransaction":
                    return None
                raise AssertionError(method)
            with self.assertRaisesRegex(ReconciliationIncomplete, "transaction_detail_unavailable"):
                await scan_wallet_history(
                    rpc=rpc, public_key=WALLET, baseline_slot=100,
                    baseline_lamports=10, archival_history_guaranteed=True,
                )
        asyncio.run(run())

    def test_balance_mismatch_never_returns_completed_result(self):
        async def run():
            async def rpc(method, params):
                if method == "getBalance":
                    return {"context": {"slot": 120}, "value": 99999}
                if method == "getSignaturesForAddress":
                    return [{"signature": "sig-new", "slot": 110}, {"signature": "sig-old", "slot": 100}]
                if method == "getTransaction":
                    return tx([100000, 0], [95000, 0])
                raise AssertionError(method)
            with self.assertRaisesRegex(ReconciliationIncomplete, "wallet_balance_discrepancy"):
                await scan_wallet_history(
                    rpc=rpc, public_key=WALLET, baseline_slot=100,
                    baseline_lamports=100000, archival_history_guaranteed=True,
                )
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
