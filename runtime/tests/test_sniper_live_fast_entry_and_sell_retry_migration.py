from pathlib import Path
import unittest


class SniperLiveFastEntryAndSellRetryMigrationTests(unittest.TestCase):
    def setUp(self):
        self.migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261216230000_sniper_live_fast_entry_and_sell_retry.sql"
        ).read_text(encoding="utf-8")

    def test_live_entry_uses_user_configured_window_not_hardcoded_15_seconds(self):
        self.assertIn("s.buy_window_seconds", self.migration)
        self.assertIn("make_interval(secs => greatest(1, least(coalesce(s.buy_window_seconds, 60), 120)))", self.migration)
        self.assertNotIn("interval '15 seconds'", self.migration)

    def test_live_entry_keeps_minimum_first_external_buy_and_health_contract(self):
        self.assertIn("t.sol_amount AS first_buy_sol", self.migration)
        self.assertIn("first_buy.first_buy_sol >= 0.001", self.migration)
        self.assertIn("s.buy_window_seconds", self.migration)

    def test_failed_sell_retries_except_pump_6024_and_unknown_waits_for_expiry(self):
        self.assertIn("IF v_status = 'failed' THEN RETURN true", self.migration)
        self.assertIn("v_error_code = 'pump_program_overflow_6024_after_fresh_quote'", self.migration)
        normalized = " ".join(self.migration.split())
        self.assertIn("IF v_status = 'failed' AND v_error_code", normalized)
        self.assertIn("v_status = 'unknown'", self.migration)
        self.assertIn("interval '180 seconds'", self.migration)
        self.assertIn("fresh balance/quote preflight", self.migration)

    def test_immediate_6024_retry_guard_migration_preserves_manual_override(self):
        migration = (
            Path(__file__).resolve().parents[1]
            / "supabase" / "migrations"
            / "20261216215400_sniper_restore_automatic_6024_retry_guard.sql"
        ).read_text(encoding="utf-8")
        self.assertIn("v_error_code = 'pump_program_overflow_6024_after_fresh_quote'", migration)
        self.assertIn("RETURN false", migration)
        self.assertIn("sniper_live_manual_exit_retry_allowed", migration)

    def test_creator_and_duplicate_position_guards_remain(self):
        self.assertIn("t.trader IS DISTINCT FROM l.creator", self.migration)
        self.assertIn("NOT EXISTS (", self.migration)
        self.assertIn("p.status IN ('buy_pending', 'open', 'sell_pending')", self.migration)


if __name__ == "__main__":
    unittest.main()
