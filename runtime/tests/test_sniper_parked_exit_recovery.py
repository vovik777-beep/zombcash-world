from pathlib import Path
import unittest


class ParkedExitRecoveryCadenceTests(unittest.TestCase):
    def test_parked_positions_are_rechecked_without_hourly_delay(self):
        source = (Path(__file__).resolve().parents[1] / "sniper_live_engine.py").read_text(encoding="utf-8")
        start = source.index("async def parked_position_recovery_worker")
        end = source.index("\n\nLIVE_DEX_MAX_IN_FLIGHT", start)
        worker = source[start:end]
        self.assertIn("interval = 30.0", worker)
        self.assertIn('rpc/sniper_live_parked_recovery_candidates', worker)
        self.assertIn('rpc/sniper_live_parked_positions', worker)
        self.assertIn('exit_reason="parked_recovery"', worker)
        self.assertNotIn("status = \"open\"", worker)
        self.assertNotIn("UPDATE sniper.positions", worker)


if __name__ == "__main__":
    unittest.main()
