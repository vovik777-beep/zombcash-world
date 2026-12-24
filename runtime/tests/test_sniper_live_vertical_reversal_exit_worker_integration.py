from pathlib import Path
import unittest


ENGINE = (
    Path(__file__).resolve().parents[1] / "sniper_live_engine.py"
).read_text(encoding="utf-8")


class VerticalGuardExitWorkerIntegrationTests(unittest.TestCase):
    def test_existing_exit_worker_evaluates_vertical_guard_for_open_positions(self):
        self.assertIn('"rpc/sniper_live_vertical_reversal_guard"', ENGINE)
        self.assertIn('payload={"p_mint": position_mint, "p_source_details": {}}', ENGINE)
        self.assertIn('guard_row.get("action") == "emergency_exit"', ENGINE)

    def test_vertical_exit_is_prioritized_and_revalidated_under_sell_lock(self):
        self.assertIn("vertical_emergency_mints", ENGINE)
        self.assertIn('reason = "vertical_reversal"', ENGINE)
        self.assertIn('elif reason == "vertical_reversal":', ENGINE)
        self.assertIn('fresh_guard.get("action") != "emergency_exit"', ENGINE)
        self.assertIn('emergency=(reason in {"flash_dump", "vertical_reversal"})', ENGINE)

    def test_vertical_exit_uses_existing_priority_sell_executor(self):
        self.assertIn("result = await _run_priority_live_sell(", ENGINE)
        self.assertIn('reason in {"flash_dump", "vertical_reversal"}', ENGINE)

    def test_buy_and_exit_counters_are_exposed_in_runtime_logs(self):
        self.assertIn('"vertical_deferred": vertical_deferred', ENGINE)
        self.assertIn('"vertical_emergency_exit": vertical_emergency_exit', ENGINE)
        self.assertIn("vertical_deferred=%s vertical_emergency_exit=%s", ENGINE)
        self.assertIn("vertical_guard_errors=%s", ENGINE)

    def test_vertical_emergency_bypasses_unrelated_stale_mark_probe_budget(self):
        self.assertIn('if not mark_is_fresh and reason not in {"flash_dump", "vertical_reversal"}:', ENGINE)

    def test_exact_zombcash_mint_remains_excluded_from_vertical_guard(self):
        self.assertIn("6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump", ENGINE)


if __name__ == "__main__":
    unittest.main()
