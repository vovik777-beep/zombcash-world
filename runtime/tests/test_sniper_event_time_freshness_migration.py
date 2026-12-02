from pathlib import Path
import unittest


MIGRATION_DIR = Path(__file__).resolve().parents[1] / "supabase" / "migrations"
PAPER_MIGRATION = (MIGRATION_DIR / "20261202231329_sniper_reject_stale_entry_trade_events.sql").read_text(encoding="utf-8")
BOTH_MIGRATION = (MIGRATION_DIR / "20261202231416_sniper_validate_event_time_for_live_entries.sql").read_text(encoding="utf-8")


class SniperEventTimeFreshnessMigrationTests(unittest.TestCase):
    def test_paper_entry_checks_event_time_and_receive_time(self):
        self.assertIn("t.received_at>=v_now-interval '30 seconds'", PAPER_MIGRATION)
        self.assertIn("t.event_at>=v_now-interval '30 seconds'", PAPER_MIGRATION)
        self.assertIn("t.event_at<=v_now+interval '5 seconds'", PAPER_MIGRATION)

    def test_live_entry_checks_event_time_and_receive_time(self):
        self.assertIn("stats.last_received_at >= pg_catalog.now() - interval '30 seconds'", BOTH_MIGRATION)
        self.assertIn("stats.last_event_at >= pg_catalog.now() - interval '30 seconds'", BOTH_MIGRATION)
        self.assertIn("stats.last_event_at <= pg_catalog.now() + interval '5 seconds'", BOTH_MIGRATION)


if __name__ == "__main__":
    unittest.main()
