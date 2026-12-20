import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from smart_money_neon_ingest import normalize_observation


class SmartMoneyNeonIngestionTests(unittest.TestCase):
    def test_normalizes_helius_style_event(self):
        row = normalize_observation({
            "mint": "So11111111111111111111111111111111111111112",
            "signature": "sig-1",
            "side": "buy",
            "solAmount": 0.25,
            "tokenAmount": 1000,
            "eventAt": 1797768000000,
            "trader": "wallet-1",
            "source": "helius_standard_ws",
        })
        self.assertIsNotNone(row)
        self.assertEqual(row["wallet"], "wallet-1")
        self.assertEqual(row["side"], "buy")
        self.assertEqual(row["sol_amount"], 0.25)
        self.assertEqual(row["source"], "helius_standard_ws")

    def test_normalizes_shrine_style_event(self):
        row = normalize_observation({
            "mint": "So11111111111111111111111111111111111111112",
            "signature": "sig-2",
            "side": "sell",
            "solAmount": 0.1,
            "tokenAmount": 500,
            "eventAt": datetime.now(timezone.utc).isoformat(),
            "trader": "wallet-2",
        }, source="shrine")
        self.assertIsNotNone(row)
        self.assertEqual(row["wallet"], "wallet-2")
        self.assertEqual(row["side"], "sell")

    def test_rejects_missing_wallet_or_invalid_amounts(self):
        base = {
            "mint": "So11111111111111111111111111111111111111112",
            "signature": "sig-3", "side": "buy",
            "solAmount": 0.1, "tokenAmount": 10,
        }
        self.assertIsNone(normalize_observation(base))
        base["trader"] = "wallet-3"
        base["solAmount"] = -1
        self.assertIsNone(normalize_observation(base))

    def test_rejects_invalid_mint_and_side(self):
        base = {
            "mint": "not-a-mint", "signature": "sig-4",
            "side": "buy", "solAmount": 0.1,
            "tokenAmount": 10, "trader": "wallet-4",
        }
        self.assertIsNone(normalize_observation(base))
        base["mint"] = "So11111111111111111111111111111111111111112"
        base["side"] = "transfer"
        self.assertIsNone(normalize_observation(base))


if __name__ == "__main__":
    unittest.main()
