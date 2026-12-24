from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "supabase"
    / "migrations"
    / "20261224130000_live_vertical_reversal_exit_protection.sql"
).read_text(encoding="utf-8")


class LiveVerticalReversalExitProtectionTests(unittest.TestCase):
    def test_requires_a_100_percent_post_entry_run_up_in_60_seconds(self):
        self.assertIn("interval '60 seconds'", MIGRATION)
        self.assertIn("stats.peak_price>=stats.first_price*2.0", MIGRATION)

    def test_exits_on_three_consecutive_lower_marks_after_small_retrace(self):
        self.assertIn("lag(m.price_sol,3)", MIGRATION)
        self.assertIn("row_number() OVER (ORDER BY m.event_at DESC,m.id DESC) AS rn", MIGRATION)
        self.assertIn("latest.rn=1", MIGRATION)
        self.assertIn("FROM sniper.token_trades m", MIGRATION)
        self.assertIn("latest.received_at>=pg_catalog.now()-interval '10 seconds'", MIGRATION)
        self.assertIn("latest.price_sol<latest.p1", MIGRATION)
        self.assertIn("latest.p1<latest.p2", MIGRATION)
        self.assertIn("latest.p2<latest.p3", MIGRATION)
        self.assertIn("latest.price_sol<=stats.peak_price*0.9975", MIGRATION)

    def test_preserves_existing_flash_dump_and_ten_percent_drawdown_guards(self):
        self.assertIn("WHERE flow.sell_sol>=10.0", MIGRATION)
        self.assertIn("max(m.price_sol)*0.90", MIGRATION)

    def test_only_rewrites_the_live_flash_dump_signal_function(self):
        self.assertIn("public.sniper_live_flash_dump_mints()", MIGRATION)
        self.assertNotIn("UPDATE sniper.positions", MIGRATION)
        self.assertNotIn("UPDATE sniper.live_orders", MIGRATION)


if __name__ == "__main__":
    unittest.main()
