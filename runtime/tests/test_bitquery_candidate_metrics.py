import unittest

from bitquery_candidate_metrics import _aggregate_rows


class BitqueryCandidateMetricsTests(unittest.TestCase):
    def test_deduplicates_trade_rows_and_transaction_fees(self):
        rows = [
            {
                "TradeIndex": 1,
                "Side": "Buy",
                "AmountsInUsd": {"Quote": "10.5"},
                "TransactionHeader": {"Hash": "sig-a", "Fee": "5000"},
            },
            {
                "TradeIndex": 1,
                "Side": "Buy",
                "AmountsInUsd": {"Quote": "10.5"},
                "TransactionHeader": {"Hash": "sig-a", "Fee": "5000"},
            },
            {
                "TradeIndex": 2,
                "Side": "Sell",
                "AmountsInUsd": {"Quote": "4.0"},
                "TransactionHeader": {"Hash": "sig-a", "Fee": "5000"},
            },
        ]
        result = _aggregate_rows(rows, max_rows=1000)
        self.assertEqual(result["volume_1h_usd"], 14.5)
        self.assertEqual(result["buy_volume_1h_usd"], 10.5)
        self.assertEqual(result["sell_volume_1h_usd"], 4.0)
        self.assertEqual(result["transactions_1h"], 1)
        self.assertEqual(result["network_fees_1h_sol"], 0.000005)
        self.assertEqual(result["trades_1h"], 2)

    def test_full_page_is_marked_partial(self):
        rows = [{
            "TradeIndex": i,
            "Side": "Buy",
            "AmountsInUsd": {"Quote": "1"},
            "TransactionHeader": {"Hash": f"sig-{i}", "Fee": "5000"},
        } for i in range(2)]
        result = _aggregate_rows(rows, max_rows=2)
        self.assertTrue(result["partial"])
        self.assertEqual(result["status"], "partial")

    def test_missing_signature_is_not_counted(self):
        result = _aggregate_rows([{
            "TradeIndex": 1,
            "Side": "Buy",
            "AmountsInUsd": {"Quote": "100"},
            "TransactionHeader": {"Fee": "5000"},
        }])
        self.assertEqual(result["trades_1h"], 0)
        self.assertEqual(result["transactions_1h"], 0)
        self.assertEqual(result["volume_1h_usd"], 0)


if __name__ == "__main__":
    unittest.main()
