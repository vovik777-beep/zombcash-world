import unittest

from sniper_execution import _jupiter_buy_error_allows_pumpportal_fallback


class JupiterBuyFallbackTests(unittest.TestCase):
    def test_explicit_no_route_errors_allow_fallback(self):
        for code in (
            "jupiter_order_http_400_no_route",
            "jupiter_order_http_404_token_not_tradable",
            "jupiter_order_http_400_insufficient_liquidity",
            "jupiter_order_http_404_unsupported_token",
        ):
            with self.subTest(code=code):
                self.assertTrue(_jupiter_buy_error_allows_pumpportal_fallback(code))

    def test_price_fee_slippage_and_execution_errors_never_fallback(self):
        for code in (
            "jupiter_dex_buy_price_or_fee_rejected",
            "jupiter_dex_round_trip_too_expensive",
            "jupiter_dex_buy_preflight_failed",
            "jupiter_buy_cost_over_cap",
            "jupiter_execute_outcome_unknown",
            "jupiter_order_http_400_slippage",
            "jupiter_order_http_429_rate_limited",
            "jupiter_order_http_400_slippage",
            "jupiter_order_http_429_rate_limited",
            "live_execution_failed",
        ):
            with self.subTest(code=code):
                self.assertFalse(_jupiter_buy_error_allows_pumpportal_fallback(code))

    def test_only_prebroadcast_provider_failures_can_fallback(self):
        for code in (
            "jupiter_order_http_400_provider_rejected",
            "jupiter_dex_reverse_quote_unavailable",
        ):
            with self.subTest(code=code):
                self.assertTrue(_jupiter_buy_error_allows_pumpportal_fallback(code))


if __name__ == "__main__":
    unittest.main()
