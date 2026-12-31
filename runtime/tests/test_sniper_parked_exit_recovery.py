from pathlib import Path
import unittest


class ParkedExitRecoverySafetyTests(unittest.TestCase):
    def test_parked_positions_are_never_sold_automatically(self):
        runtime = Path(__file__).resolve().parents[1]
        source = (runtime / "sniper_live_engine.py").read_text(encoding="utf-8")
        start = source.index("async def parked_position_recovery_worker")
        end = source.index("\n\nLIVE_DEX_MAX_IN_FLIGHT", start)
        worker = source[start:end]
        self.assertIn('state["parkedRecoveryStatus"] = "disabled_by_operator"', worker)
        self.assertIn("return", worker)
        self.assertNotIn("_run_priority_live_sell", worker)
        self.assertNotIn("submit_live_order", worker)
        self.assertNotIn("rpc/sniper_live_parked_recovery_candidates", worker)

    def test_multi_account_reads_use_execution_rpc_failover(self):
        runtime = Path(__file__).resolve().parents[1]
        source = (runtime / "sniper_execution.py").read_text(encoding="utf-8")
        start = source.index("execution_read = method in")
        end = source.index("\n", start)
        self.assertIn('"getMultipleAccounts"', source[start:end])


if __name__ == "__main__":
    unittest.main()
