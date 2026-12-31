from pathlib import Path
import unittest


class FailedSellZeroBalanceReconciliationTests(unittest.TestCase):
    def test_external_zero_balance_rpc_requires_exact_zero_and_chain_failure_proof(self):
        source = (Path(__file__).resolve().parents[1] / "sniper_live_engine.py").read_text(encoding="utf-8")
        start = source.index("async def _reconcile_failed_sell_external_zero_balance")
        end = source.index("\n\nasync def _verified_retryable_exit_balance", start)
        helper = source[start:end]
        self.assertIn('wallet.get("orderStatus") != "failed"', helper)
        self.assertIn('raw_amount != 0', helper)
        self.assertIn('amount != 0', helper)
        self.assertIn('"p_chain_failure_verified": chain_failure_verified', helper)
        self.assertIn('rpc/sniper_live_position_close_external_zero_balance', helper)
        self.assertIn('meta.get("err") is None', helper)

    def test_zero_balance_path_is_wired_into_exit_retry(self):
        source = (Path(__file__).resolve().parents[1] / "sniper_live_engine.py").read_text(encoding="utf-8")
        start = source.index("async def _verified_retryable_exit_balance")
        end = source.index("\n\nasync def _verified_confirmed_sell_wallet_balance", start)
        verifier = source[start:end]
        self.assertIn("_reconcile_failed_sell_external_zero_balance(", verifier)
        self.assertIn("position_id=position_id", verifier)
        self.assertIn("expected_quantity=expected_quantity", verifier)

    def test_confirmed_zero_balance_path_remains_separate(self):
        source = (Path(__file__).resolve().parents[1] / "sniper_live_engine.py").read_text(encoding="utf-8")
        self.assertIn("rpc/sniper_live_position_close_confirmed_zero_balance", source)
        self.assertIn("rpc/sniper_live_position_close_external_zero_balance", source)


if __name__ == "__main__":
    unittest.main()
