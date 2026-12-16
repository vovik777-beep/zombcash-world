import unittest
from corto_trade_feed import normalize_corto_trade

MINT = "5iJvdUJow6DKNYyfchD9Vv2p3RupyGF1X3k3mXncpump"

class CortoTradeNormalizationTests(unittest.TestCase):
    def test_normalizes_documented_pump_buy_event(self):
        event = normalize_corto_trade({
            "schemaVersion": "buy_sell_event_v1",
            "signature": "sig-1",
            "mint": MINT,
            "txType": "buy",
            "pool": "pump-fun",
            "price": 2.5e-8,
            "timestamp": 1774541469000,
            "solAmount": 0.16,
            "tokenAmount": 5569785.018801,
            "txSigner": "Trader",
            "slot": 409019833,
        }, received_at_ms=1774541469100)
        self.assertIsNotNone(event)
        self.assertEqual(event["provider"], "corto")
        self.assertEqual(event["side"], "buy")
        self.assertEqual(event["event_at_ms"], 1774541469000)
        self.assertEqual(event["received_at_ms"], 1774541469100)
        self.assertEqual(event["trader"], "Trader")

    def test_ignores_non_pump_and_invalid_events(self):
        self.assertIsNone(normalize_corto_trade({
            "signature": "sig", "mint": MINT, "txType": "buy",
            "pool": "raydium.amm", "price": 1, "timestamp": 1774541469000,
        }, received_at_ms=1774541469100))
        self.assertIsNone(normalize_corto_trade({
            "signature": "sig", "mint": "bad", "txType": "buy",
            "pool": "pump-fun", "price": 1, "timestamp": 1774541469000,
        }, received_at_ms=1774541469100))

    def test_keeps_stale_event_for_latency_measurement(self):
        event = normalize_corto_trade({
            "signature": "sig", "mint": MINT, "txType": "sell",
            "pool": "pump.swap", "price": 1e-8, "timestamp": 1774541400,
        }, received_at_ms=1774541469100)
        self.assertEqual(event["event_at_ms"], 1774541400000)

if __name__ == "__main__":
    unittest.main()
