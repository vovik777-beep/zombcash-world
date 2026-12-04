import unittest

from sniper_live_engine import (
    LIVE_ENTRY_MIN_LIQUIDITY_USD,
    candidate_liquidity_is_safe,
)


class LiveEntryLiquidityGuardTests(unittest.TestCase):
    def test_rejects_missing_or_invalid_liquidity(self):
        for value in (None, "", "unknown", float("nan"), float("inf"), 0, 141.46, 4999.99):
            with self.subTest(value=value):
                self.assertFalse(candidate_liquidity_is_safe(value))

    def test_accepts_only_liquidity_at_or_above_floor(self):
        self.assertEqual(LIVE_ENTRY_MIN_LIQUIDITY_USD, 5000.0)
        self.assertTrue(candidate_liquidity_is_safe(5000))
        self.assertTrue(candidate_liquidity_is_safe("12500.50"))


if __name__ == "__main__":
    unittest.main()
