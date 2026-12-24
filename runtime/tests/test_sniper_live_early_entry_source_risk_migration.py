from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "20261224180000_early_entry_source_risk_and_live_mark_tape.sql"


class EarlyEntryAndLiveMarkTapeMigrationTests(unittest.TestCase):
    def test_candidate_source_spike_is_checked_before_buy(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("p_source_details jsonb", sql)
        self.assertIn("price_change_5m_pct >= 100", sql)
        self.assertIn("interval '30 minutes'", sql)
        self.assertIn("recent_source_reported_100pct_plus_5m_runup", sql)

    def test_live_position_marks_are_persisted_and_bounded(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS sniper.live_position_price_marks", sql)
        self.assertIn("INSERT INTO sniper.live_position_price_marks", sql)
        self.assertIn("interval '24 hours'", sql)

    def test_existing_exit_worker_signal_uses_live_mark_tape(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("CREATE OR REPLACE FUNCTION public.sniper_live_flash_dump_mints()", sql)
        self.assertIn("FROM sniper.live_position_price_marks lm", sql)
        self.assertIn("post_spike", sql.lower())
        self.assertIn("REVOKE ALL ON FUNCTION public.sniper_live_flash_dump_mints()", sql)

    def test_exact_zombcash_mint_remains_excluded(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump", sql)


if __name__ == "__main__":
    unittest.main()
